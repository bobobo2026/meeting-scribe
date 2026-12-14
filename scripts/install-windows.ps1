$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$AppName = "腾讯会议纪要助手"
$FeedUrl = if ($env:MEETING_SCRIBE_UPDATE_FEED_URL) { $env:MEETING_SCRIBE_UPDATE_FEED_URL } else { "https://spacebit.cn/meeting-scribe/releases/latest-win.json" }

if (-not [Environment]::Is64BitOperatingSystem) {
    Write-Error "当前版本需要 64 位 Windows 10 / Windows 11 系统。"
    exit 1
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("ms_win_install_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null

try {
    Write-Host "1/4 获取最新版本信息..." -ForegroundColor Cyan
    $Manifest = Invoke-RestMethod -Uri ($FeedUrl + "?t=" + [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()) -TimeoutSec 20
    $Version = [string]$Manifest.version
    $DownloadUrl = [string]$Manifest.downloadUrl
    $ExpectedSha = if ($Manifest.sha256) { ([string]$Manifest.sha256).Trim().ToLowerInvariant() } else { "" }

    Write-Host "2/4 下载 $AppName v$Version ..." -ForegroundColor Cyan
    $ZipPath = Join-Path $TmpDir "app.zip"
    $ProgressPreference = "Continue"
    Invoke-WebRequest -Uri $DownloadUrl -OutFile $ZipPath -UseBasicParsing

    if ($ExpectedSha) {
        Write-Host "3/4 校验安装包完整性 (SHA-256)..." -ForegroundColor Cyan
        $ActualSha = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($ActualSha -ne $ExpectedSha) {
            throw "SHA-256 校验不匹配！期望 $ExpectedSha，实际 $ActualSha"
        }
    }

    $UnpackDir = Join-Path $TmpDir "unpacked"
    Expand-Archive -Path $ZipPath -DestinationPath $UnpackDir -Force

    $SrcDir = $null
    if (Test-Path (Join-Path $UnpackDir "$AppName.exe")) {
        $SrcDir = $UnpackDir
    } else {
        foreach ($d in Get-ChildItem -Path $UnpackDir -Directory) {
            if (Test-Path (Join-Path $d.FullName "$AppName.exe")) {
                $SrcDir = $d.FullName
                break
            }
        }
    }
    if (-not $SrcDir) {
        throw "解压后未找到 $AppName.exe"
    }

    $InstallDir = Join-Path $env:LOCALAPPDATA "Programs\$AppName"
    Write-Host "4/4 安装到 $InstallDir ..." -ForegroundColor Cyan

    Get-Process -Name $AppName -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 600

    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Copy-Item -Path (Join-Path $SrcDir "*") -Destination $InstallDir -Recurse -Force
    Get-ChildItem -Path $InstallDir -Recurse -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue

    $ExePath = Join-Path $InstallDir "$AppName.exe"

    # Create Desktop & Start Menu shortcuts
    $WshShell = New-Object -ComObject WScript.Shell
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $StartMenuDir = Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs"
    foreach ($dir in @($DesktopDir, $StartMenuDir)) {
        if ($dir -and (Test-Path $dir)) {
            $lnk = $WshShell.CreateShortcut((Join-Path $dir "$AppName.lnk"))
            $lnk.TargetPath = $ExePath
            $lnk.WorkingDirectory = $InstallDir
            $lnk.Description = "腾讯会议纪要助手 - 双轨录音与 AI 纪要"
            $lnk.IconLocation = "$ExePath,0"
            $lnk.Save()
        }
    }

    Write-Host "✅ 安装完成！已创建桌面与开始菜单快捷方式，正在打开 $AppName v$Version ..." -ForegroundColor Green
    Start-Process -FilePath $ExePath -WorkingDirectory $InstallDir
}
finally {
    Remove-Item -LiteralPath $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
}
