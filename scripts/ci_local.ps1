# 在本地把 CI 的 windows 那一档跑一遍（不改 GitHub、不联网也能跑）
#
# 为什么要有这个：`.github/workflows/ci.yml` 只有推上去才跑，等于"改 CI 的时候没人验"。
# 2026-12-14 那一轮就给 CI 加单测步骤时吃过这个亏——只能在本地手工把命令抄一遍，
# 抄漏一步也没人发现。这个脚本就是把 windows job 的五步原样搬下来：
#   1. 语法编译检查（python -m compileall -q mnemo scripts）
#   2. 单测全跑（scripts/run_tests.ps1）
#   3. 起服务（隔离的 data/logs，不碰仓库里的数据）
#   4. 冒烟五连（scripts/smoke_test.py）
#   5. 造 4 条夹具 → /v1/export 断 limit=2 恰好 2 条记忆行
#
# 用法：
#   pwsh -File scripts/ci_local.ps1 -Python .venv\Scripts\python.exe
#   pwsh -File scripts/ci_local.ps1 -Python .venv\Scripts\python.exe -Port 7801
#
# 注意：它只模拟 windows 那一档（用 curl.exe、pwsh）。ubuntu 那一档的命令基本一致，
# 差别在 install 与 python 解释器；不要用它替代真 CI，它是"推之前先自己咬一次"。
param(
    [string]$Python = "python",
    [string]$Repo = (Split-Path $PSScriptRoot -Parent),
    [int]$Port = 7799,
    [string]$Models = "",
    [switch]$Keep
)

$ErrorActionPreference = "Stop"
function Step($n, $m) { Write-Host ""; Write-Host "== $n  $m ==" -ForegroundColor Cyan }
function Die($m) { Write-Host "[CI失败] $m" -ForegroundColor Red; exit 1 }

$Repo = (Resolve-Path $Repo).Path
Push-Location $Repo
$tmp = Join-Path $env:TEMP ("ci_local_" + (Get-Date -Format "yyyyMMdd_HHmmss"))
New-Item -ItemType Directory -Force $tmp | Out-Null
# 假令牌：故意写成"看起来就不像凭据"的形式，并且拆成两段拼——原来抄了 CI 里那串
# 32 位十六进制，被仓里的 secret-scan 当成真凭据拦下提交（规则就是"赋给 TOKEN 的 32 位十六进制"）。
# 这个值只是本机临时服务的口令，随便什么字符串都行。
$env:MNEMO_TOKEN = 'ci-local-' + 'not-a-secret'
$env:MNEMO_SCHEDULER = "0"
$env:PYTHONUNBUFFERED = "1"

try {
    # 2026-12-14：先把端口判掉。这台机上别的活会占 7791 之类（实测是题库的 collect_server），
    # 原来照样起服务、再冒烟打到别人身上：health 回了个不相干的 JSON、write 404，
    # 报出来像"记忆库坏了"，还白跑一遍 40 秒单测。现在开跑前就判，并把人话写清楚。
    $busy = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($busy.Count -gt 0) {
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($busy[0].OwningProcess)"
        $cmd = if ($owner) { $owner.CommandLine } else { "(命令未知)" }
        Die "端口 $Port 已被占用（PID $($busy[0].OwningProcess)：$cmd）。换一个 -Port，或先把那个服务停掉"
    }

    # ---------- 1. 语法编译 ----------
    Step "1/5" "语法编译检查"
    & $Python -m compileall -q mnemo scripts
    if ($LASTEXITCODE -ne 0) { Die "compileall 不过（退出码 $LASTEXITCODE）" }

    # ---------- 2. 单测 ----------
    Step "2/5" "单测全跑（scripts/test_*.py）"
    & pwsh -NoProfile -File (Join-Path $Repo "scripts\run_tests.ps1") -Python $Python -Quiet
    if ($LASTEXITCODE -ne 0) { Die "单测有红（退出码 $LASTEXITCODE）" }

    # ---------- 3~5. 起服务 → 冒烟 → 导出 limit（同一步内做完） ----------
    Step "3/5" "起服务（隔离目录：$tmp）"
    $argList = @(
        (Join-Path $Repo "scripts\run_local.py"),
        "--host", "127.0.0.1", "--port", "$Port",
        "--data", (Join-Path $tmp "data"),
        "--logs", (Join-Path $tmp "logs")
    )
    if ($Models) { $argList += @("--models", $Models) }
    $outLog = Join-Path $tmp "out.log"
    $errLog = Join-Path $tmp "err.log"
    $proc = Start-Process $Python -ArgumentList $argList -PassThru `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog
    $health = $null
    $waited = 0
    try {
        for ($i = 1; $i -le 45; $i++) {
            Start-Sleep -Seconds 1
            $waited = $i
            try { $health = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2; break } catch {}
            if ($proc.HasExited) { break }
        }
        if (-not $health) {
            Write-Host "45 秒内没起来，stderr："
            Get-Content $errLog -Tail 60 -ErrorAction SilentlyContinue
            Die "服务没起来（端口 $Port）"
        }
        Write-Host "  服务起来了（第 $waited 秒）：backend=$($health.vector_backend) embed=$($health.embed)"

        Step "4/5" "冒烟五连"
        & $Python (Join-Path $Repo "scripts\smoke_test.py") --base "http://127.0.0.1:$Port" --token $env:MNEMO_TOKEN
        if ($LASTEXITCODE -ne 0) { Die "冒烟失败（退出码 $LASTEXITCODE）" }

        Step "5/5" "造夹具 → 导出 limit 断言"
        $seed = @(
            '{"content":"导出限额夹具一：铸铁锅开锅要抹油养膜，跟其余三件毫无关系。"}',
            '{"content":"导出限额夹具二：羽绒服收纳别压真空袋，跟其余三件毫无关系。"}',
            '{"content":"导出限额夹具三：阳台绿萝十天浇一次水，跟其余三件毫无关系。"}',
            '{"content":"导出限额夹具四：链条雨天骑完擦干上油，跟其余三件毫无关系。"}'
        )
        foreach ($b in $seed) {
            curl.exe -s -X POST -H "X-Mnemo-Token: $env:MNEMO_TOKEN" -H "Content-Type: application/json" `
                --data-raw $b "http://127.0.0.1:$Port/v1/write" | Out-Null
        }
        # 只数 type=memory：不限量时后面还跟 type=edge，数总行数会在有边的库上假红。
        $total = @(curl.exe -s -H "X-Mnemo-Token: $env:MNEMO_TOKEN" "http://127.0.0.1:$Port/v1/export" | Select-String '"type": "memory"').Count
        $got = @(curl.exe -s -H "X-Mnemo-Token: $env:MNEMO_TOKEN" "http://127.0.0.1:$Port/v1/export?limit=2" | Select-String '"type": "memory"').Count
        Write-Host "  全量记忆行=$total，limit=2 记忆行=$got"
        if ($total -lt 4) { Die "夹具没造够（$total 条），limit 断言不可信" }
        if ($got -ne 2) { Die "导出接口 limit 没生效：limit=2 给了 $got 条" }
    }
    finally {
        if ($proc -and -not $proc.HasExited) { Stop-Process -Id $proc.Id -Force }
    }

    Write-Host ""
    Write-Host "本地 CI 五步全过（等于 windows 那一档）。" -ForegroundColor Green
    if (-not $Keep) { Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue }
    else { Write-Host "  临时目录保留：$tmp" }
}
finally {
    Pop-Location
}
