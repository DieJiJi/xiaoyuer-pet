# prepare-stage.ps1
# 准备打包暂存目录 build/stage/{backend, defaults}，并执行硬性安全与版权审计。
[CmdletBinding()]
param(
    [string]$RepoRoot = ""
)

$ErrorActionPreference = "Stop"
if (-not $RepoRoot) {
    $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
}

$stageRoot = Join-Path $RepoRoot "build\stage"
$backendDir = Join-Path $stageRoot "backend"
$defaultsDir = Join-Path $stageRoot "defaults"
$defaultsSkillsDir = Join-Path $defaultsDir "skills"
$defaultsMotionsSampleDir = Join-Path $defaultsDir "motions\sample"

Write-Host "[stage] Cleaning backend & defaults staging directories..."
if (Test-Path $backendDir) { Remove-Item -Recurse -Force $backendDir }
if (Test-Path $defaultsDir) { Remove-Item -Recurse -Force $defaultsDir }

New-Item -ItemType Directory -Force -Path $backendDir | Out-Null
New-Item -ItemType Directory -Force -Path $defaultsSkillsDir | Out-Null
New-Item -ItemType Directory -Force -Path $defaultsMotionsSampleDir | Out-Null

# 1. 复制本地语音服务所需的精简 Python 源码（不含测试、不含 config.json、不含密钥/日志）
$backendFiles = @(
    "voice_service.py",
    "local_router.py",
    "shell_ws.py",
    "skill_runtime.py",
    "whitelist.py"
)
foreach ($f in $backendFiles) {
    $src = Join-Path $RepoRoot $f
    if (-not (Test-Path $src)) {
        throw "Missing required backend source file: $src"
    }
    Copy-Item -Force $src (Join-Path $backendDir $f)
}
Write-Host "[stage] Copied $($backendFiles.Count) backend Python modules."

# 2. 复制 config.example.json 占位模板（严禁复制真实 config.json）
$exampleCfg = Join-Path $RepoRoot "config.example.json"
if (-not (Test-Path $exampleCfg)) {
    throw "Missing config.example.json at $exampleCfg"
}
Copy-Item -Force $exampleCfg (Join-Path $defaultsDir "config.example.json")

# 3. 复制默认技能目录到 defaults/skills 与 backend/skills（排除 __pycache__ 和 .pyc）
# 同时打包进 resources/defaults/skills（用于用户数据目录种子初始化）与 resources/backend/skills（本地回退）
$srcSkills = Join-Path $RepoRoot "skills"
$backendSkillsDir = Join-Path $backendDir "skills"
New-Item -ItemType Directory -Force -Path $backendSkillsDir | Out-Null
$copiedSkillNames = @()
if (Test-Path $srcSkills) {
    Get-ChildItem -Path $srcSkills -Directory | ForEach-Object {
        $skillName = $_.Name
        $copiedSkillNames += $skillName
        foreach ($targetRoot in @($defaultsSkillsDir, $backendSkillsDir)) {
            $dstSkill = Join-Path $targetRoot $skillName
            New-Item -ItemType Directory -Force -Path $dstSkill | Out-Null
            Get-ChildItem -Path $_.FullName -File | Where-Object { $_.Extension -notin @(".pyc", ".pyo") } | ForEach-Object {
                Copy-Item -Force $_.FullName (Join-Path $dstSkill $_.Name)
            }
        }
    }
}
Write-Host "[stage] Copied $($copiedSkillNames.Count) skill(s) into defaults/skills and backend/skills: $($copiedSkillNames -join ', ')"

# 4. 复制动作包模板：硬性规则——排除 motions/sample/clips/*.webm，仅附带 manifest.json + README.md
$srcMotionsSample = Join-Path $RepoRoot "shell\web\motions\sample"
foreach ($mf in @("manifest.json", "README.md")) {
    $srcFile = Join-Path $srcMotionsSample $mf
    if (-not (Test-Path $srcFile)) {
        throw "Missing motion template file: $srcFile"
    }
    Copy-Item -Force $srcFile (Join-Path $defaultsMotionsSampleDir $mf)
}
$excludedWebms = Get-ChildItem -Path (Join-Path $srcMotionsSample "clips") -Filter "*.webm" -ErrorAction SilentlyContinue
$excludedCount = if ($excludedWebms) { @($excludedWebms).Count } else { 0 }
Write-Host "[stage] NOTICE: Excluded $excludedCount non-commercial WebM clip(s) from motions/sample/clips/*.webm (shipping manifest.json + README.md only)."

# 5. 硬性安全审计：确保暂存目录中绝对不含真实密钥配置或非商用 WebM / 模型权重
$forbiddenFiles = Get-ChildItem -Path $stageRoot -Recurse -File | Where-Object {
    $_.Name -ieq "config.json" -or
    $_.Name -ieq "pet_token.txt" -or
    $_.Extension -iin @(".webm", ".wav", ".ckpt", ".pth", ".log")
}
if ($forbiddenFiles) {
    $list = ($forbiddenFiles | Select-Object -ExpandProperty FullName) -join "`n"
    throw "SECURITY/COMPLIANCE AUDIT FAILED! Forbidden files found in staging:`n$list"
}

Write-Host "[stage] Staging audit PASSED (0 secrets, 0 WebM clips)."
