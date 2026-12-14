$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ServerDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ResourcesDir = Split-Path -Parent $ServerDir
$WebDir = Join-Path $ResourcesDir "web"
$UvBin = Join-Path $ResourcesDir "bin\uv.exe"
$ReqFile = Join-Path $ServerDir "requirements.txt"

$AppSupport = if ($env:MEETING_SCRIBE_DATA_DIR) { $env:MEETING_SCRIBE_DATA_DIR } else { Join-Path $env:LOCALAPPDATA "MeetingScribe" }
$RuntimeDir = Join-Path $AppSupport "runtime"
$VenvDir = Join-Path $RuntimeDir ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$DepsStamp = Join-Path $RuntimeDir ".deps_sha256"
$PyCacheDir = Join-Path $RuntimeDir "pycache"

$env:TMP = Join-Path $AppSupport "tmp"
$env:TEMP = $env:TMP
$env:UV_PYTHON_INSTALL_DIR = Join-Path $RuntimeDir "python"
$env:UV_CACHE_DIR = Join-Path $RuntimeDir "uv-cache"
$env:UV_HTTP_TIMEOUT = "45"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONPYCACHEPREFIX = $PyCacheDir
$env:PYTHONUTF8 = "1"
$env:MEETING_SCRIBE_WEB_DIR = $WebDir
$env:MEETING_SCRIBE_DATA_DIR = $AppSupport
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ServerDir;$($env:PYTHONPATH)" } else { $ServerDir }

New-Item -ItemType Directory -Force -Path $env:TMP, $RuntimeDir, $env:UV_PYTHON_INSTALL_DIR, $PyCacheDir | Out-Null

function Emit-Progress([int]$pct, [string]$msg) {
    Write-Output "MS_SETUP_PROGRESS|$pct|$msg"
}

if (-not (Test-Path $UvBin)) {
    $cmdUv = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmdUv) {
        $UvBin = $cmdUv.Source
    } else {
        Write-Error "内置运行时引导程序 uv.exe 缺失：$UvBin"
        exit 1
    }
}

if (-not (Test-Path $ReqFile)) {
    Write-Error "缺少依赖清单文件：$ReqFile"
    exit 1
}

$CurHash = (Get-FileHash -Path $ReqFile -Algorithm SHA256).Hash.ToLowerInvariant()
$InstalledHash = if (Test-Path $DepsStamp) { (Get-Content -Path $DepsStamp -Raw).Trim().ToLowerInvariant() } else { "" }

if (-not (Test-Path $PythonExe) -or ($InstalledHash -ne $CurHash)) {
    Emit-Progress 12 "首次运行正在初始化独立 Python 3.12 运行环境（无需手动装 Python）..."
    if (-not (Test-Path $PythonExe)) {
        & $UvBin venv --python 3.12 $VenvDir
        if ($LASTEXITCODE -ne 0) {
            Emit-Progress 22 "正在切换国内加速镜像获取 Python 3.12 运行时..."
            $env:UV_PYTHON_INSTALL_MIRROR = "https://ghfast.top/https://github.com/astral-sh/python-build-standalone/releases/download"
            & $UvBin venv --python 3.12 $VenvDir
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    }

    Emit-Progress 38 "正在安装本机免费 Whisper 与 CAM++ 深度声纹引擎（约 30-90 秒，仅首次需要）..."
    & $UvBin pip install --python $PythonExe -r $ReqFile -i "https://pypi.tuna.tsinghua.edu.cn/simple"
    if ($LASTEXITCODE -ne 0) {
        Emit-Progress 54 "正在切换阿里云镜像安装本地语音转写引擎..."
        & $UvBin pip install --python $PythonExe -r $ReqFile -i "https://mirrors.aliyun.com/pypi/simple/"
        if ($LASTEXITCODE -ne 0) {
            Emit-Progress 68 "正在尝试 PyPI 官方源安装本地语音转写引擎..."
            & $UvBin pip install --python $PythonExe -r $ReqFile
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    }

    Set-Content -Path $DepsStamp -Value $CurHash -NoNewline -Encoding ASCII
    Remove-Item -Path $env:UV_CACHE_DIR -Recurse -Force -ErrorAction SilentlyContinue
    Emit-Progress 88 "本地 AI 语音引擎安装完成，正在启动服务..."
} else {
    Emit-Progress 80 "正在唤醒本地免费 Whisper 语音转写引擎..."
}

Set-Location $RuntimeDir
$port = if ($env:PORT) { $env:PORT } else { "8765" }
& $PythonExe -B -m uvicorn app.main:app --host 127.0.0.1 --port $port
exit $LASTEXITCODE
