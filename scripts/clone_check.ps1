# 模拟"别人 clone 下来，能不能装得上、跑得起"
# 只用一份干净 clone + 新 venv + 官方 pip 源，不加任何本机已有的东西。
#
# 默认就从"这个脚本所在的那个仓库"克隆一份——对任何 clone 下来的人都能直接用；
# 想模拟"从 GitHub 上 clone"，传远端地址即可：-Oss https://github.com/<你>/mnemo.git
param([string]$Oss = (Split-Path $PSScriptRoot -Parent), [string]$Work = (Join-Path $env:TEMP 'clone_check'))

$ErrorActionPreference = 'Stop'
function T($m) { Write-Host ""; Write-Host ">>> $m" }
function Die($m) { Write-Host "[失败] $m" -ForegroundColor Red; exit 1 }

$sw = [System.Diagnostics.Stopwatch]::StartNew()
if (Test-Path $Work) { Remove-Item $Work -Recurse -Force }
New-Item -ItemType Directory -Force $Work | Out-Null
$repo = Join-Path $Work 'mnemo'

T "1) clone（本地仓，等价别人 git clone）"
& git clone --quiet $Oss $repo
if ($LASTEXITCODE -ne 0) { Die "clone 失败" }
Write-Host ("   文件数 {0}，用时 {1:N1}s" -f (Get-ChildItem $repo -Recurse -File).Count, $sw.Elapsed.TotalSeconds)
$sw.Restart()

T "2) 建 venv（python 3.13）"
& py.exe -3 -m venv (Join-Path $Work '.venv')
if ($LASTEXITCODE -ne 0) { Die "venv 建不起来（本机没有 python 3.13？）" }
$py = Join-Path $Work '.venv\Scripts\python.exe'
& $py -m pip install --quiet --upgrade pip --index-url https://pypi.org/simple
Write-Host ("   venv 就绪，用时 {0:N1}s" -f $sw.Elapsed.TotalSeconds)
$sw.Restart()

T "3) pip install -r requirements.txt（官方源）"
& $py -m pip install --quiet -r (Join-Path $repo 'requirements.txt') --index-url https://pypi.org/simple
if ($LASTEXITCODE -ne 0) { Die "依赖装不上" }
Write-Host ("   依赖装完，用时 {0:N1}s" -f $sw.Elapsed.TotalSeconds)
$sw.Restart()

T "4) 单测（scripts/run_tests.ps1）"
& pwsh -NoProfile -File (Join-Path $repo 'scripts\run_tests.ps1') -Python $py -Quiet
if ($LASTEXITCODE -ne 0) { Die "单测有红（退出码 $LASTEXITCODE）" }
Write-Host ("   用时 {0:N1}s" -f $sw.Elapsed.TotalSeconds)
$sw.Restart()

T "5) 本地 CI 五步（没有 models，看它能不能退化着跑起来）"
& pwsh -NoProfile -File (Join-Path $repo 'scripts\ci_local.ps1') -Python $py -Port 7803
if ($LASTEXITCODE -ne 0) { Die "本地 CI 不过（退出码 $LASTEXITCODE）" }
Write-Host ("   用时 {0:N1}s" -f $sw.Elapsed.TotalSeconds)

T "完成：clone → venv → 依赖 → 单测 → CI 五步，全部在干净目录里跑通"
Write-Host "   目录 $Work"
