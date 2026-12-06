# MiniDVR2ProRes installer (per-user, no administrator rights needed)
$ErrorActionPreference = 'Stop'
$AppName = 'MiniDVR2ProRes'
$Version = '1.2.0'
$Src  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Dest = Join-Path $env:LOCALAPPDATA $AppName

Write-Host ""
Write-Host "=== $AppName V$Version installer ==="
Write-Host "Install folder: $Dest"
Write-Host ""

# ---------- 1. Python 3 (with Tk) ----------
function Test-Py {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'SilentlyContinue'
    $f = Join-Path $env:TEMP 'mdvr_pycheck.py'
    Set-Content -Path $f -Value 'import sys, tkinter; sys.exit(0 if sys.version_info >= (3, 8) else 1)' -Encoding ASCII
    $global:LASTEXITCODE = 1
    & py -3 $f 2>&1 | Out-Null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $old
    return $ok
}

if (-not (Test-Py)) {
    Write-Host "[!] Python 3.8 or newer (with Tk) was not found."
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        $a = Read-Host "Install Python 3.12 now using winget? (Y/N)"
        if ($a -match '^[Yy]') {
            winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
            Write-Host ""
            Write-Host "Python was installed. Please CLOSE this window and run install.bat again."
            exit 0
        }
    }
    Write-Host ""
    Write-Host "Install Python 3 from https://www.python.org/downloads/windows/"
    Write-Host "  - keep 'tcl/tk and IDLE' checked"
    Write-Host "  - keep 'py launcher' checked"
    Write-Host "Then run install.bat again."
    exit 1
}
Write-Host "[OK] Python found."

# ---------- 2. Copy program files ----------
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($f in 'mdvr2prores.py', 'README.txt', 'uninstall.bat', 'uninstall.ps1') {
    $p = Join-Path $Src $f
    if (Test-Path $p) { Copy-Item $p $Dest -Force }
}
Write-Host "[OK] Files copied."

# ---------- 3. ffmpeg ----------
function Test-Ffmpeg($path) {
    try {
        $o = & $path -version 2>&1 | Out-String
        return ($o -match 'ffmpeg version')
    } catch { return $false }
}

$ffDest = Join-Path $Dest 'ffmpeg.exe'
$ffOk = $false
if ((Test-Path $ffDest) -and (Test-Ffmpeg $ffDest)) {
    $ffOk = $true
    Write-Host "[OK] ffmpeg already installed in the app folder."
} else {
    $cmd = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    if ($cmd -and (Test-Ffmpeg $cmd.Source)) {
        $ffOk = $true
        Write-Host "[OK] ffmpeg found on PATH: $($cmd.Source)"
    }
}

if (-not $ffOk) {
    Write-Host ""
    Write-Host "ffmpeg is required (it does the actual conversion)."
    $a = Read-Host "Download ffmpeg automatically now? About 30-150 MB (Y/N)"
    if ($a -match '^[Yy]') {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $ProgressPreference = 'SilentlyContinue'
        $urls = @(
            'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip',
            'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'
        )
        $tmp = Join-Path $env:TEMP 'mdvr2prores_ffmpeg'
        foreach ($u in $urls) {
            try {
                Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
                New-Item -ItemType Directory -Force -Path $tmp | Out-Null
                Write-Host "Downloading: $u"
                $zip = Join-Path $tmp 'ffmpeg.zip'
                Invoke-WebRequest -Uri $u -OutFile $zip -UseBasicParsing
                Write-Host "Extracting..."
                Expand-Archive -Path $zip -DestinationPath (Join-Path $tmp 'x') -Force
                $exe = Get-ChildItem -Path (Join-Path $tmp 'x') -Recurse -Filter ffmpeg.exe | Select-Object -First 1
                if ($exe) {
                    Copy-Item $exe.FullName $ffDest -Force
                    if (Test-Ffmpeg $ffDest) { $ffOk = $true; break }
                }
            } catch {
                Write-Host "  failed: $($_.Exception.Message)"
            }
        }
        Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($ffOk) {
    Write-Host "[OK] ffmpeg is ready."
} else {
    Write-Host "[!] ffmpeg is not installed yet."
    Write-Host "    Put ffmpeg.exe into this folder by hand:  $Dest"
    Write-Host "    (or the program will ask you to pick ffmpeg.exe at first start)"
}

# ---------- 4. Shortcuts ----------
$pyw = (Get-Command pyw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw) { $pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
if (-not $pyw) {
    Write-Host "[!] pyw.exe not found; shortcuts were not created. Start the app with:  py -3 `"$Dest\mdvr2prores.py`""
} else {
    if ((Split-Path -Leaf $pyw) -ieq 'pyw.exe') { $LaunchArgs = "-3 `"$Dest\mdvr2prores.py`"" }
    else { $LaunchArgs = "`"$Dest\mdvr2prores.py`"" }

    $ws = New-Object -ComObject WScript.Shell
    function New-Link($path) {
        $l = $ws.CreateShortcut($path)
        $l.TargetPath = $pyw
        $l.Arguments = $LaunchArgs
        $l.WorkingDirectory = $Dest
        $l.Description = "$AppName V$Version"
        $l.Save()
    }
    $startMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
    New-Link (Join-Path $startMenu "$AppName.lnk")
    Write-Host "[OK] Start menu shortcut created."

    $a = Read-Host "Create a desktop shortcut too? (Y/N)"
    if ($a -match '^[Yy]') {
        New-Link (Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk")
        Write-Host "[OK] Desktop shortcut created."
    }
}

Write-Host ""
Write-Host "=== Done. Start '$AppName' from the Start menu. ==="
Write-Host "Installed in: $Dest"
