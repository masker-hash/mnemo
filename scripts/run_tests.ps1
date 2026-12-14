# 单测总入口（2026-12-13 加）。
# 为什么要它：26 个 test_*.py 原来各跑各的，上线前得手点 26 次，也就没人真点全。
# 现在一条命令跑完，任何一个挂了都返回非 0，能直接挂进自检或 CI。
#
# 用法：
#   pwsh -NoProfile -File scripts\run_tests.ps1              # 全跑
#   pwsh -NoProfile -File scripts\run_tests.ps1 -Filter absent   # 只跑名字含 absent 的
#   pwsh -NoProfile -File scripts\run_tests.ps1 -Python 'F:\...\python.exe'
#
# 判据：每个脚本都用「进程退出码」判过不过（各测试内部自己 sys.exit / assert），
# 不看 stdout 里的字，避免打印格式一变就误判。
param(
    [string]$Python = '',
    [string]$Filter = '',
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $here

# 2026-12-14：Windows 上给子进程钉死 UTF-8。GitHub 的 windows-latest runner 控制台是
# cp1252，测试脚本 print 中文就 UnicodeEncodeError（首跑挂 38/45，全败在这），而本机控制台
# 是 65001 所以一直看不出来。环境变量设一次，比在每个测试里加 reconfigure 稳。
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

# 解释器：显式传 > 环境变量 > 同目录 venv > PATH 上的 python
if (-not $Python) { $Python = $env:MNEMO_PY }
if (-not $Python) {
    $venv = Join-Path (Split-Path -Parent $root) '_pclab\venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venv) { $Python = $venv }
}
if (-not $Python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $Python = $cmd.Source } else { $Python = 'python' }
}

$tests = Get-ChildItem -LiteralPath $here -Filter 'test_*.py' | Sort-Object Name
if ($Filter) { $tests = $tests | Where-Object { $_.Name -match $Filter } }
if (-not $tests) { Write-Error "没有匹配的测试文件（Filter=$Filter）"; exit 2 }

$pass = 0
$fail = @()
$failed = @()
$sw = [System.Diagnostics.Stopwatch]::StartNew()

foreach ($t in $tests) {
    $out = & $Python $t.FullName 2>&1
    $code = $LASTEXITCODE
    if ($code -eq 0) {
        $pass++
        if (-not $Quiet) { Write-Host ("[过] " + $t.Name) }
    } else {
        $failed += $t.Name
        $tail = ($out | Select-Object -Last 12) -join "`n"
        $fail += ("{0}`n{1}" -f $t.Name, $tail)
        Write-Host ("[挂] " + $t.Name)
    }
}
$sw.Stop()

$total = @($tests).Count
Write-Host ""
Write-Host ("单测：{0}/{1} 过，用时 {2:N1}s，解释器 {3}" -f $pass, $total, $sw.Elapsed.TotalSeconds, $Python)
if ($failed.Count -gt 0) {
    Write-Host "没过的："
    foreach ($f in $fail) { Write-Host "----"; Write-Host $f }
    exit 1
}
exit 0
