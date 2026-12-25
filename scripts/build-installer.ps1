# build-installer.ps1
# 一键构建小鱼儿桌宠 Windows 用户级 NSIS 安装包（Phase 1）。
[CmdletBinding()]
param(
    [switch]$SkipPythonEmbed,
    [switch]$DirOnly
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ShellDir = Join-Path $RepoRoot "shell"
$DistDir = Join-Path $RepoRoot "dist"
$ElectronDist = Join-Path $ShellDir "node_modules\electron\dist"

Write-Host "=== XiaoYuErPet Packaging Phase 1 ==="
Write-Host "[build] RepoRoot: $RepoRoot"

if (-not (Test-Path (Join-Path $ElectronDist "electron.exe"))) {
    throw "Existing Electron 33.2.1 dist not found at $ElectronDist. Run 'npm install' in shell/ first."
}

# 1. 准备 backend 与 defaults 暂存目录（含安全与 WebM 排除审计）
& (Join-Path $PSScriptRoot "prepare-stage.ps1") -RepoRoot $RepoRoot

# 2. 准备嵌入式 Python 3.13.12（含最小依赖与冒烟测试）
if (-not $SkipPythonEmbed) {
    & (Join-Path $PSScriptRoot "prepare-python-embed.ps1") -RepoRoot $RepoRoot
}

# 3. 检查 electron-builder 可用性
$ebCli = Join-Path $ShellDir "node_modules\electron-builder\cli.js"
if (-not (Test-Path $ebCli)) {
    throw "electron-builder is not installed in shell/node_modules. Install with: npm --prefix shell install --save-dev electron-builder"
}
$nodeCmd = Get-Command node -ErrorAction Stop
$nodeExe = $nodeCmd.Source

# 4. 运行 electron-builder（使用 npmmirror 镜像加速 NSIS 工具下载，Electron 复用本地 dist）
$env:ELECTRON_BUILDER_BINARIES_MIRROR = "https://npmmirror.com/mirrors/electron-builder-binaries/"
$global:LASTEXITCODE = 0
Push-Location $ShellDir
try {
    if ($DirOnly) {
        Write-Host "[build] Running electron-builder (--dir unpacked mode)..."
        & $nodeExe $ebCli --config ..\build\electron-builder.yml --win --x64 --dir
    } else {
        Write-Host "[build] Running electron-builder (NSIS user-level installer)..."
        & $nodeExe $ebCli --config ..\build\electron-builder.yml --win nsis --x64
    }
    if ($LASTEXITCODE -ne 0) {
        throw "electron-builder exited with code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

# 5. 最终产物安全审计（检查 dist/win-unpacked 中绝无真实 config.json 与非商用 WebM）
$unpackedDir = Join-Path $DistDir "win-unpacked"
if (Test-Path $unpackedDir) {
    $leaks = Get-ChildItem -Path $unpackedDir -Recurse -File | Where-Object {
        $_.Name -ieq "config.json" -or
        $_.Name -ieq "pet_token.txt" -or
        $_.Extension -ieq ".webm"
    }
    if ($leaks) {
        $leakList = ($leaks | Select-Object -ExpandProperty FullName) -join "`n"
        throw "POST-BUILD AUDIT FAILED! Forbidden files found in $unpackedDir :`n$leakList"
    }
    Write-Host "[build] Post-build unpacked audit PASSED (0 config.json, 0 .webm files)."
}

# 6. 汇报安装包产物
$installers = Get-ChildItem -Path $DistDir -Filter "*Setup*.exe" -ErrorAction SilentlyContinue
if ($installers) {
    foreach ($inst in $installers) {
        $sizeMB = [math]::Round($inst.Length / 1MB, 2)
        Write-Host "[build] Installer ready: $($inst.FullName) ($sizeMB MB)"
    }
} else {
    Write-Host "[build] Build finished (no Setup .exe in dir-only mode). Output dir: $DistDir"
}
