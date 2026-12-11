# 开始评测：先在本机找记忆库；找到就打开它自己的题库页面（同源，什么浏览器都能跑），
# 没挂题库就用本地文件打开，找不到库就直接开题库让人照页面提示填。
# 面向不懂电脑的人：双击「开始评测.bat」即可，不需要 Python，不需要填地址。
param([switch]$DryRun)

$ErrorActionPreference = "SilentlyContinue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$page = Join-Path $here "记忆库评测器.html"

if (-not (Test-Path -LiteralPath $page)) {
    Write-Host ""
    Write-Host "没找到「记忆库评测器.html」——这个文件夹不完整，重新解压一次题库再试。" -ForegroundColor Yellow
    Write-Host ""
    exit 1
}

$found = $null
$count = 0
foreach ($port in 7788, 7789, 7790) {
    try {
        $h = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $port) -TimeoutSec 2
    } catch { continue }
    # 只认记忆库：/health 里同时有向量后端和模型名
    if ($h.vector_backend -and $h.embed) {
        $found = "http://127.0.0.1:{0}" -f $port
        $sum = 0
        if ($h.counts) { $sum = ($h.counts.PSObject.Properties | Measure-Object -Property Value -Sum).Sum }
        if (-not $sum) { $sum = 0 }
        $count = [int]$sum
        break
    }
}

$url = $null
$via = ""

if ($found) {
    # 题库要是已经挂在这个库上（/bench/），就直接用它自己的网址打开：
    # 同一个来源，浏览器不拦，Chrome / Edge / Firefox 都一样。
    $benchOk = $false
    try {
        $r = Invoke-WebRequest -Uri ($found + "/bench/") -TimeoutSec 3 -UseBasicParsing
        $benchOk = ($r.StatusCode -eq 200)
    } catch { $benchOk = $false }

    if ($benchOk) {
        $url = $found + "/bench/?base=" + [uri]::EscapeDataString($found)
        $via = "题库已经挂在记忆库上，用它的网址打开"
    } else {
        $url = ([uri]$page).AbsoluteUri + "?base=" + [uri]::EscapeDataString($found)
        $via = "题库还没挂到记忆库上，用本地文件打开"
    }
    Write-Host ""
    Write-Host "  找到记忆库：$found" -ForegroundColor Green
    Write-Host ("  库里现在 {0} 条。地址已经填好了，打开后直接点「开始跑分」。" -f $count)
    Write-Host ("  （{0}）" -f $via) -ForegroundColor DarkGray
} else {
    $url = ([uri]$page).AbsoluteUri
    Write-Host ""
    Write-Host "  没找到正在跑的记忆库。" -ForegroundColor Yellow
    Write-Host "  先把记忆库启动起来（双击记忆库文件夹里的「启动.bat」），再双击本工具。"
    Write-Host "  也可以先这样用：下面打开的页面里，手动填库地址。"
}

Write-Host ""
Write-Host "  打开题库…"

if ($DryRun) {
    Write-Host "  [试运行] 本来会打开：$url" -ForegroundColor DarkGray
    exit 0
}

Start-Process $url
Start-Sleep -Seconds 2
exit 0
