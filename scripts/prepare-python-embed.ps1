# prepare-python-embed.ps1
# 准备嵌入式 Python 3.13.12 运行时（build/stage/python-embed）并注入语音服务最小依赖集。
[CmdletBinding()]
param(
    [string]$RepoRoot = "",
    [string]$PythonVersion = "3.13.12",
    [switch]$ForceRebuild
)

$ErrorActionPreference = "Stop"
if (-not $RepoRoot) {
    $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
}

$cacheDir = Join-Path $RepoRoot "build\cache"
$embedDir = Join-Path $RepoRoot "build\stage\python-embed"
$zipName = "python-$PythonVersion-embed-amd64.zip"
$zipPath = Join-Path $cacheDir $zipName
$readyMarker = Join-Path $embedDir ".embed-ready-$PythonVersion"

if ((Test-Path $readyMarker) -and (-not $ForceRebuild)) {
    Write-Host "[python-embed] Already prepared at $embedDir (use -ForceRebuild to refresh)."
    exit 0
}

New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null

# 1. 下载或复用缓存的嵌入式 Python zip（约 10.43 MB）
if (-not (Test-Path $zipPath)) {
    $urls = @(
        "https://registry.npmmirror.com/-/binary/python/$PythonVersion/$zipName",
        "https://www.python.org/ftp/python/$PythonVersion/$zipName"
    )
    $downloaded = $false
    foreach ($u in $urls) {
        Write-Host "[python-embed] Downloading $zipName from $u ..."
        try {
            & curl.exe -fSL --retry 2 --connect-timeout 15 -o $zipPath $u
            if ($LASTEXITCODE -eq 0 -and (Test-Path $zipPath) -and ((Get-Item $zipPath).Length -gt 1000000)) {
                $downloaded = $true
                break
            }
        } catch {
            Write-Warning "[python-embed] Download failed from $u : $($_.Exception.Message)"
        }
        if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    }
    if (-not $downloaded) {
        throw "Failed to download $zipName from all mirrors. Consider PyInstaller onedir fallback."
    }
}
$zipMB = [math]::Round((Get-Item $zipPath).Length / 1MB, 2)
Write-Host "[python-embed] Using $zipPath ($zipMB MB)"

# 2. 解压嵌入式 Python
if (Test-Path $embedDir) { Remove-Item -Recurse -Force $embedDir }
New-Item -ItemType Directory -Force -Path $embedDir | Out-Null
Expand-Archive -Path $zipPath -DestinationPath $embedDir -Force

# 3. 修改 python3XX._pth 启用 import site 并添加 Lib\site-packages 与 ..\backend
$pthFile = Get-ChildItem -Path $embedDir -Filter "python*._pth" | Select-Object -First 1
if (-not $pthFile) {
    throw "Could not find python*._pth in $embedDir"
}
$pthLines = Get-Content -Path $pthFile.FullName
$newLines = @()
foreach ($line in $pthLines) {
    if ($line -match '^\s*#\s*import site\s*$') {
        $newLines += "Lib\site-packages"
        $newLines += "..\backend"
        $newLines += "import site"
    } else {
        $newLines += $line
    }
}
if ($newLines -notcontains "import site") {
    $newLines += "Lib\site-packages"
    $newLines += "..\backend"
    $newLines += "import site"
}
Set-Content -Path $pthFile.FullName -Value $newLines -Encoding Ascii

# 4. 注入最小第三方依赖（优先从同版本本机 Python site-packages 拷贝，零额外下载）
$dstSite = Join-Path $embedDir "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $dstSite | Out-Null

$hostPyVer = (& python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')").Trim()
$hostSite = (& python -c "import site; print(site.getsitepackages()[-1])").Trim()

if ($hostPyVer -eq $PythonVersion -and (Test-Path $hostSite)) {
    Write-Host "[python-embed] Copying minimal dependencies from matching host Python $hostPyVer ($hostSite)..."
    $itemsToCopy = @(
        "numpy",
        "numpy.libs",
        "websockets",
        "sounddevice.py",
        "_sounddevice.py",
        "_sounddevice_data",
        "cffi",
        "pycparser"
    )
    foreach ($item in $itemsToCopy) {
        $src = Join-Path $hostSite $item
        if (Test-Path $src) {
            Copy-Item -Recurse -Force $src (Join-Path $dstSite $item)
        } else {
            Write-Warning "[python-embed] Optional/expected item not found in host site-packages: $src"
        }
    }
    # 拷贝 _cffi_backend*.pyd
    Get-ChildItem -Path $hostSite -Filter "_cffi_backend*.pyd" | ForEach-Object {
        Copy-Item -Force $_.FullName (Join-Path $dstSite $_.Name)
    }
    # 清理 site-packages 中的 __pycache__ 以减小安装包体积
    Get-ChildItem -Path $dstSite -Directory -Recurse -Filter "__pycache__" | Remove-Item -Recurse -Force
} else {
    Write-Host "[python-embed] Host Python ($hostPyVer) != $PythonVersion; installing minimal packages via pip --target..."
    & python -m pip install --no-compile --target $dstSite numpy websockets sounddevice
    if ($LASTEXITCODE -ne 0) {
        throw "pip install into embedded site-packages failed."
    }
}

# 5. 冒烟验证嵌入式 Python 能独立导入所有核心依赖与 voice_service
$embedPy = Join-Path $embedDir "python.exe"
$smokeOut = & $embedPy -c "import sys, numpy, websockets, sounddevice, voice_service; print('EMBED_OK', sys.version.split()[0], numpy.__version__, websockets.__version__)"
if ($LASTEXITCODE -ne 0) {
    throw "Embedded Python smoke check failed!"
}
Write-Host "[python-embed] Smoke check: $smokeOut"

Set-Content -Path $readyMarker -Value (Get-Date -Format "o") -Encoding Ascii
$totalBytes = (Get-ChildItem -Path $embedDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host "[python-embed] Ready! Unpacked size: $([math]::Round($totalBytes / 1MB, 2)) MB"
