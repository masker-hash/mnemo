# 发版前一键自检：单测 → 本地 CI 五步 → 发布包验收
#
# 为什么要有这个：这三件事以前是三套命令，靠人记；漏跑一个都不报错，
# 只是"以为绿了"。这里的顺序是有讲究的：
#   1. 单测（快，最先挂，省时间）
#   2. 本地 CI 五步（会真起服务、写夹具、断导出 limit）
#   3. verify_package（只认发布包产物：条目/无私货/自带 runtime 能起来/health/write/search）
#
# 用法：
#   pwsh -NoProfile -File scripts\release_check.ps1 -Python <venv python> [-Port 7797] [-Models <dir>] [-Package <zip>]
# 不传 -Package 时自动取 dist 下最新的 mnemo-win64-*.zip；没有就跳过第三步（会明确说跳过，不假装通过）。
#
# 退出码 0 = 三步全过；1 = 有一步没过（哪一步会在汇总里写明）。

param(
    [Parameter(Mandatory = $true)][string]$Python,
    [int]$Port = 7797,
    [string]$Models = "",
    [string]$Package = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$results = @()

function Step($name, $block) {
    Write-Host ""
    Write-Host "==== $name ====" -ForegroundColor Cyan
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $ok = $false
    try { $ok = (& $block) } catch { $ok = $false; Write-Host ("异常：" + $_.Exception.Message) -ForegroundColor Red }
    $sw.Stop()
    $script:results += [pscustomobject]@{ 步骤 = $name; 结果 = $(if ($ok) { '过' } else { '红' }); 用时 = ('{0:N0}s' -f $sw.Elapsed.TotalSeconds) }
    return $ok
}

$ok1 = Step "1/3 全量单测" {
    & (Join-Path $root 'scripts\run_tests.ps1') -Python $Python -Quiet
    $LASTEXITCODE -eq 0
}

$ok2 = Step "2/3 本地 CI 五步" {
    $a = @{ Python = $Python; Port = $Port }
    if ($Models) { $a.Models = $Models }
    & (Join-Path $root 'scripts\ci_local.ps1') @a
    $LASTEXITCODE -eq 0
}

if (-not $Package) {
    $dist = Join-Path (Split-Path $root -Parent) 'dist'
    $Package = (Get-ChildItem $dist -Filter 'mnemo-win64-*.zip' -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
}

if (-not $Package -or -not (Test-Path $Package)) {
    Write-Host ""
    Write-Host "3/3 包级验收：跳过——没找到发布包（dist 下没有 mnemo-win64-*.zip）。" -ForegroundColor Yellow
    Write-Host "    这一步不能算过：真要发版，先用 打包绿色版.ps1 打一个包再跑。" -ForegroundColor Yellow
    $results += [pscustomobject]@{ 步骤 = '3/3 包级验收'; 结果 = '跳过'; 用时 = '-' }
    $ok3 = $true
} else {
    $ok3 = Step "3/3 包级验收（$([System.IO.Path]::GetFileName($Package))）" {
        & $Python (Join-Path $root 'scripts\ops\verify_package.py') $Package
        $LASTEXITCODE -eq 0
    }
}

Write-Host ""
Write-Host "==== 汇总 ====" -ForegroundColor Cyan
$results | Format-Table -AutoSize | Out-String | Write-Host

if ($ok1 -and $ok2 -and $ok3) {
    Write-Host "发版自检全部通过。" -ForegroundColor Green
    exit 0
} else {
    Write-Host "有步骤没过，别发版。上面每步的完整输出已经打在前面。" -ForegroundColor Red
    exit 1
}
