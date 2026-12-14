# 打包绿色版：主仓 → 一个"解压双击就能用"的 Windows 包
#
# 为什么要有这个脚本：2026-12-11 第一次做绿色包是手工一步步敲的（下 emb 版 Python、
# 手改 _pth、装 pip、装依赖、复制代码、写 bat、压缩），四十分钟而且容易漏步。
# 以后每改一次主仓都要重打一次，必须沉淀成一条命令。
#
# 它在做什么（以及为什么这么做）：
#   1. 用 python.org 的 embeddable 版（10MB，自带 vcruntime140.dll），
#      不依赖用户机器上装过 Python，也不依赖 VC 运行库
#   2. 手工给 emb 版装 pip：它的 python313._pth 默认注释掉 import site，
#      不解开就永远找不到 site-packages
#   3. 只装"起服务必需"的 8 个包。requirements.txt 里的 huggingface_hub / onnx
#      只在"下模型/量化模型"时用，绿色包预置好模型，不需要它们（省 40MB）
#   4. runtime 缓存复用：装一次约 4 分钟，之后每次重打包只复制代码 + 压缩
#
# 用法（脚本放仓库根，产物落在仓库同级的 dist/）：
#   pwsh -File 打包绿色版.ps1                          # 有缓存就复用，没缓存就现装
#   pwsh -File 打包绿色版.ps1 -ModelDir D:\m\bge-small # 指模型目录（仓库里没有模型）
#   pwsh -File 打包绿色版.ps1 -RebuildRuntime          # 作废缓存重装（依赖要更新时）
#   pwsh -File 打包绿色版.ps1 -NoZip                   # 只出目录不压缩（调试用）
#
# 前置：模型目录里要有 model_quantized.onnx + tokenizer.json
#       （从 HF 拉 bge-small-zh-v1.5 再 quantize_model.py 量化，见 README「模型」一节）
#
# 产物：
#   dist\mnemo-win64\                目录（可先跑一遍验证）
#   dist\mnemo-win64-YYYYMMDD.zip    分发用
#   dist\mnemo-win64-YYYYMMDD.zip.sha256
param(
    # 默认就是本脚本所在目录（脚本放在仓库根）
    [string]$Repo = $PSScriptRoot,
    # 产物目录：仓库同级的 dist
    [string]$Out  = (Join-Path (Split-Path $PSScriptRoot -Parent) "dist"),
    # 模型目录：仓库里没有模型（太大不进 git），必须指定或用默认的相对位置。
    # 2026-12-14 修：默认原来写的是 models\bge-small-zh-v1.5 这个子目录，而
    # scripts\fetch_model.py --dest models 是平铺写到 models\ 下的（config.json /
    # tokenizer.json / model_quantized.onnx 三个文件直接躺在 models 根）。照 README
    # 走完第 4 步再打包，会卡在"模型目录不存在"，等于默认值是在坑按文档操作的人。
    # 现在默认对齐 fetch_model 的实际输出；真用子目录的人显式传 -ModelDir 即可。
    [string]$ModelDir = (Join-Path $PSScriptRoot "models"),
    [string]$PyUrl = "https://www.python.org/ftp/python/3.13.7/python-3.13.7-embed-amd64.zip",
    # 镜像默认清华；若遇到 403 或超时，加 -PipIndex https://pypi.org/simple 走官方源
    [string]$PipIndex = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [switch]$RebuildRuntime,
    [switch]$NoZip,
    [switch]$NoVerify,
    # 2026-12-14 加：组装目录每个约 179MB，打包十几次就堆到 GB 级（实测 18 个 / 3.6GB）。
    # 不传这个参数 = 一个都不删（脚本从不在没被要求时动磁盘）；传 2 = 只留最新 2 个，
    # 并且只删名字匹配 mnemo-win64-build-YYYYMMDD-HHMMSS 的目录，删前逐个打印大小。
    [int]$PruneBuilds = 0,
    # 2026-12-14 加：跳过发行脱敏。只在「自己机器上试包」时用，产物禁止外发。
    [switch]$SkipRedact
)

$ErrorActionPreference = "Stop"
function Say($m) { Write-Host $m }
function Step($n, $m) { Write-Host ""; Write-Host "== $n  $m ==" -ForegroundColor Cyan }

# 复制目录用 robocopy 而不是 Copy-Item。
# 2026-12-11 实测：runtime 里有 3409 个小文件，Copy-Item -Recurse 在 F 盘要跑 10 分钟以上，
# 中途看起来像"卡死"（日志一行不动），极易被误判成 hang 然后杀掉进程。
# robocopy /MT:16 多线程复制，同一份内容 1-2 分钟；退出码 0-7 都是成功（>=8 才是真失败）。
function CopyTree($src, $dst) {
    # robocopy 不在某些受限环境的 PATH 里，用 System32 的绝对路径
    $rc = Join-Path $env:SystemRoot "System32\robocopy.exe"
    if (-not (Test-Path $rc)) { $rc = "robocopy" }
    & $rc $src $dst /E /MT:16 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy 失败（退出码 $LASTEXITCODE）：$src -> $dst" }
    $global:LASTEXITCODE = 0
}

$name    = "mnemo-win64"
$stamp   = Get-Date -Format "yyyyMMdd"
# 组装目录带时分秒：**不要**用固定名。
# 2026-12-11 实测：固定的 dist\mnemo-win64 在 Windows 上经常删不干净——
# Defender 实时扫描会成批锁住 site-packages 下的文件，rd /s /q 报
# "The handle is invalid"，且删到一半就停，随后 New-Item 复用旧目录、
# Copy-Item 又往旧目录里套，整个打包静默卡死 30 分钟没人知道。
# 每次换一个新目录，最坏也只是留下一个待清理的垃圾目录，不会毁掉构建。
$buildTag = Get-Date -Format "HHmmss"
$pkg     = Join-Path $Out "$name-build-$stamp-$buildTag"
$cache   = Join-Path $Out "_runtime-cache"
$zipPath = Join-Path $Out "$name-$stamp.zip"

# 起服务必需的包（不含 huggingface_hub / onnx）
$PKGS = @(
    "fastapi>=0.110",
    "uvicorn>=0.29",
    "pydantic>=2.6",
    "numpy>=1.26,<3",
    "onnxruntime>=1.17",
    "tokenizers>=0.15",
    "sqlite-vec>=0.1.6",
    "jieba>=0.42"
)

Say "打包绿色版"
Say "  主仓   = $Repo"
Say "  产物   = $zipPath"
Say "  模型   = $ModelDir"

# ---------- 0. 前置检查 ----------
Step "0/6" "前置检查"
if (-not (Test-Path (Join-Path $Repo "mnemo\api.py"))) { Say "主仓路径不对：找不到 mnemo\api.py"; exit 1 }
if (-not (Test-Path $ModelDir)) { Say "模型目录不存在：$ModelDir"; exit 1 }
foreach ($f in @("model_quantized.onnx", "tokenizer.json")) {
    if (-not (Test-Path (Join-Path $ModelDir $f))) { Say "模型目录缺 $f"; exit 1 }
}
foreach ($f in @("mnemo\api.py", "mnemo\profile.py", "mnemo\search_ops.py", "mnemo\write_ops.py", "scripts\run_local.py")) {
    if (-not (Test-Path (Join-Path $Repo $f))) { Say "主仓缺 $f"; exit 1 }
}
$head = ""
try { $head = (git -C $Repo rev-parse --short HEAD).Trim() } catch { }
$dirty = @()
try { $dirty = git -C $Repo status --porcelain } catch { }
if ($head) {
    Say "  主仓 HEAD = $head"
    if ($dirty) {
        Say "  [警告] 工作区有未提交改动，包里的代码将不等于任何已发布版本：" -ForegroundColor Yellow
        $dirty | ForEach-Object { Say "    $_" }
    }
} else {
    Say "  [警告] 读不到 git HEAD（不是 git 仓库？），跳过版本标记" -ForegroundColor Yellow
}

# 语法自检（不启动服务）
$py = Get-Command python -ErrorAction SilentlyContinue
if ($py) {
    $errs = @()
    Get-ChildItem (Join-Path $Repo "mnemo") -Filter *.py -Recurse |
        Where-Object { $_.FullName -notmatch '__pycache__' } | ForEach-Object {
            $o = & python -c "import py_compile,sys; py_compile.compile(sys.argv[1], doraise=True)" $_.FullName 2>&1
            if ($LASTEXITCODE -ne 0) { $errs += "$($_.Name): $o" }
        }
    if ($errs.Count) { Say "编译不通过，拒绝打包："; $errs | ForEach-Object { Say "  $_" }; exit 1 }
    Say "  语法自检通过"
} else {
    Say "  [警告] 本机没 python，跳过语法自检" -ForegroundColor Yellow
}

New-Item -ItemType Directory -Force -Path $Out | Out-Null

# ---------- 1. runtime ----------
Step "1/6" "准备 Python runtime"
$cachePy = Join-Path $cache "python.exe"
if ($RebuildRuntime -and (Test-Path $cache)) {
    Say "  -RebuildRuntime：作废旧缓存"
    Remove-Item $cache -Recurse -Force
}

if (Test-Path $cachePy) {
    Say "  复用缓存 $(Join-Path $cache 'python.exe')"
} else {
    Say "  首次构建，需联网下载 + 装依赖（约 4 分钟）"
    New-Item -ItemType Directory -Force -Path $cache | Out-Null
    $zip = Join-Path $Out "_pyemb.zip"
    Say "  下载 embeddable Python ..."
    Invoke-WebRequest -Uri $PyUrl -OutFile $zip -TimeoutSec 120 -UseBasicParsing
    Expand-Archive -Path $zip -DestinationPath $cache -Force
    Remove-Item $zip -Force

    # 解开 site（不解开就找不到 site-packages）+ 把上级目录放进 sys.path
    $pth = Join-Path $cache "python313._pth"
    if (-not (Test-Path $pth)) {
        $pth = (Get-ChildItem $cache -Filter "python*._pth" | Select-Object -First 1).FullName
    }
    @(
        "python313.zip",
        ".",
        "Lib\site-packages",
        "..",
        "import site"
    ) | Set-Content $pth -Encoding ASCII

    New-Item -ItemType Directory -Force -Path (Join-Path $cache "Lib\site-packages") | Out-Null

    $g = Join-Path $Out "_get-pip.py"
    Say "  装 pip ..."
    Invoke-WebRequest -Uri "https://bootstrap.pypa.io/get-pip.py" -OutFile $g -TimeoutSec 120 -UseBasicParsing
    & (Join-Path $cache "python.exe") $g --no-warn-script-location | Out-Null
    Remove-Item $g -Force

    Say "  装依赖（setuptools 先装：jieba 是 sdist，没有它会 build 失败）..."
    & (Join-Path $cache "python.exe") -m pip install --no-warn-script-location -q -i $PipIndex setuptools wheel | Out-Null
    & (Join-Path $cache "python.exe") -m pip install --no-warn-script-location -q -i $PipIndex @PKGS | Out-Null

    $ok = & (Join-Path $cache "python.exe") -c "import fastapi,uvicorn,pydantic,numpy,onnxruntime,tokenizers,jieba,sqlite_vec;print('ok')" 2>&1
    if ($LASTEXITCODE -ne 0 -or $ok -notmatch "ok") { Say "依赖装完但 import 失败："; Say $ok; exit 1 }
    Say "  依赖验证通过"
}

# ---------- 2. 组装目录 ----------
Step "2/6" "组装 $name"
Remove-Item $pkg -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $pkg | Out-Null

CopyTree $cache (Join-Path $pkg "runtime")
CopyTree (Join-Path $Repo "mnemo") (Join-Path $pkg "mnemo")
CopyTree (Join-Path $Repo "scripts") (Join-Path $pkg "scripts")
# 2026-12-13：docs 原来不进包，于是"scripts\ops 怎么跑"这类说明在解压后根本看不到。
# docs 合计约 1 MB（4 张图 0.9 MB），值得放进去：包自带的说明比线上文档更容易被翻到。
CopyTree (Join-Path $Repo "docs") (Join-Path $pkg "docs")
foreach ($f in @("README.md", "LICENSE", "CHANGELOG.md")) {
    $src = Join-Path $Repo $f
    if (Test-Path $src) { Copy-Item $src $pkg -Force }
}

New-Item -ItemType Directory -Force -Path (Join-Path $pkg "models") | Out-Null
foreach ($f in @("model_quantized.onnx", "tokenizer.json", "config.json")) {
    $src = Join-Path $ModelDir $f
    if (Test-Path $src) { Copy-Item $src (Join-Path $pkg "models") -Force }
}

# 清 pycache / 测试残留
Get-ChildItem $pkg -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
Get-ChildItem $pkg -Recurse -File -Filter "*.pyc" -ErrorAction SilentlyContinue | Remove-Item -Force
# 2026-12-14：包里居然带着 mnemo\.git（隐藏目录，388 个文件 / 3.6MB）。
# 它是评测站那份子仓的历史，用户用不到；更要紧的是旧提交里还留着改造前的私有文案
# （脱敏只改工作区文件，改不了 commit 里的东西）。必须带走，断言另有一道闸。
Get-ChildItem $pkg -Recurse -Force -Directory -Filter ".git" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
foreach ($junk in @("data", "logs", ".env", ".env.bak", "_o.log", "_e.log", "诊断报告.txt")) {
    $p = Join-Path $pkg $junk
    if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}
# 2026-12-13（0.6.30）：包里不许出现"改之前的备份"和"评测残留日志"。
# 起因：0.6.29 的包实测带着 mnemo/api.py.bak、mnemo/panel.html.bak（改前的副本）
# 和 mnemo/bench_site/results/*.log（跑评测留下的）。解压之后用户看到两个同名文件，
# 不知道该双击/信任哪一个——这类东西不该跟着发布包走出去。
# 只删"派生文件"，不删 bench_site 的 html/json（那是评测站的页面与数据）。
Get-ChildItem $pkg -Recurse -File -Filter "*.bak*" -ErrorAction SilentlyContinue | Remove-Item -Force
Get-ChildItem $pkg -Recurse -File -Filter "*.orig*" -ErrorAction SilentlyContinue | Remove-Item -Force
Get-ChildItem $pkg -Recurse -File -Filter "*.log" -ErrorAction SilentlyContinue | Remove-Item -Force
foreach ($j in @("bench_site\results\_tmp", "bench_site\results\.cache")) {
    $p = Join-Path $pkg $j
    if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}

# ---------- 2b. 瘦身 ----------
# 2026-12-14：226MB 的包里有一大块运行时根本用不到，白占下载和解压时间（3792 个文件）：
#   jieba\analyse / jieba\posseg / jieba\lac_small：我们只用 jieba 分词
#       （mnemo\text.py 里就是 import jieba 之后 lcut），TF-IDF 词表、词性标注、
#       字向量三个附件都用不到 —— 29MB / 43 个文件
#   pip / setuptools / _distutils_hack：绿色包里不需要再 pip install 任何东西 —— 8.6MB / 828 文件
#   hf_xet：只在"从 HuggingFace 下载模型"时用到，绿色包模型已预置在 models\ —— 9.7MB
# 删完立刻用包内 python 做一次运行自检（还真的切一句中文），删坏了当场就失败，不会等到用户双击。
$trimList = @(
    "Lib\site-packages\jieba\analyse",
    "Lib\site-packages\jieba\posseg",
    "Lib\site-packages\jieba\lac_small",
    "Lib\site-packages\pip",
    "Lib\site-packages\setuptools",
    "Lib\site-packages\_distutils_hack",
    # 2026-12-14：setuptools 被删掉后，它留下的这个 .pth 每次启动都在 site 里
    # import 一次 _distutils_hack，于是 python 一启动就往 stderr 打一段
    # ModuleNotFoundError（自检就是这么抓出来的）。这个 shim 对运行毫无用处，一并删掉。
    "Lib\site-packages\distutils-precedence.pth",
    "Lib\site-packages\hf_xet"
)
$beforeMB = 0
foreach ($t in $trimList) {
    $p = Join-Path (Join-Path $pkg "runtime") $t
    if (Test-Path $p) {
        if (Test-Path $p -PathType Container) {
            $beforeMB += ((Get-ChildItem $p -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1MB)
            Remove-Item $p -Recurse -Force -ErrorAction SilentlyContinue
        } else {
            $beforeMB += ((Get-Item $p).Length / 1MB)
            Remove-Item $p -Force -ErrorAction SilentlyContinue
        }
    }
}
$chk = & (Join-Path $pkg "runtime\python.exe") -c "import fastapi,uvicorn,numpy,onnxruntime,tokenizers,jieba,sqlite_vec;print('ok', '/'.join(jieba.lcut('记忆库检索提速方案')))" 2>&1
# 注意：$chk 是"行数组"，对数组用 -notmatch 会返回"所有不匹配的行"（恒为真）。
# 要先拼成一段字符串再判断，否则自检永远报失败。
$chkText = ($chk -join "`n")
if ($LASTEXITCODE -ne 0 -or $chkText -notmatch 'ok\s') { Say "瘦身后运行自检失败，打包中止："; Say $chkText; exit 1 }
Say ("  瘦身完成：少 {0:N1} MB（自检 {1}）" -f $beforeMB, (($chkText -split "`n" | Where-Object { $_ -match '^ok ' }) -join ' '))

# ---------- 3. 启动器 ----------
Step "3/6" "写启动器与说明"
$bat = @'
@echo off
chcp 936 >nul
title 记忆库
cd /d "%~dp0"

set PY=runtime\python.exe
if not exist "%PY%" goto :broken

echo ==========================================
echo    记忆库 - 双击启动
echo ==========================================
echo.

if not exist ".env" (
  echo [1/2] 第一次运行，正在生成访问密码...
  "%PY%" scripts\gen_token.py --write >nul 2>nul
)
set "TK="
for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
  if /i "%%A"=="MNEMO_TOKEN" set "TK=%%B"
)
if "%TK%"=="" (
  "%PY%" scripts\gen_token.py --write >nul 2>nul
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /i "%%A"=="MNEMO_TOKEN" set "TK=%%B"
  )
)

rem 2026-12-13（0.6.44）：原来在括号块里用 `netstat | findstr`，管道在块内会失效，
rem 每个端口都被当成"被占用"，于是永远兜底到 7788——恰好 7788 被占时就必然起不来。
rem 改成先落一份 netstat 到临时文件，再逐端口 findstr（已实测）。

rem 2026-12-14：先看看是不是已经有一份记忆库在跑。
rem 原来的顺序是"扫端口→7788 被占就换 7790 起第二个实例"，而第二个实例
rem 指着同一个 data 目录，两个进程抢同一个 sqlite 文件——纯属自找麻烦。
rem 而且不能只探 7788：上次因为 7788 被别人占着，服务可能在 7790 上，
rem 所以先按 logs\port.txt 记下的端口探一次，再兜底探 7788。
set "RUNPORT="
if exist "logs\port.txt" set /p RUNPORT=<"logs\port.txt"
set "RUNP="
if defined RUNPORT "%PY%" -c "import urllib.request;b=urllib.request.urlopen('http://127.0.0.1:%RUNPORT%/health',timeout=2).read();raise SystemExit(0 if b'schema' in b else 1)" >nul 2>nul
if defined RUNPORT if not errorlevel 1 set "RUNP=%RUNPORT%"
if not defined RUNP "%PY%" -c "import urllib.request;b=urllib.request.urlopen('http://127.0.0.1:7788/health',timeout=2).read();raise SystemExit(0 if b'schema' in b else 1)" >nul 2>nul
if not defined RUNP if not errorlevel 1 set "RUNP=7788"
if not defined RUNP goto :ports

echo 检测到记忆库已经在这台机器上运行（端口 %RUNP%），直接打开页面...
start "" "http://127.0.0.1:%RUNP%/?token=%TK%"
echo.
echo   网页地址（复制到浏览器）：
echo   http://127.0.0.1:%RUNP%/?token=%TK%
echo.
echo   * 别重复开服务，同一个 data 目录被两个进程抢会出问题。
echo   * 想彻底停下来：双击本文件夹里的"停止.bat"。
echo.
pause
exit /b 0

:ports
rem 2026-12-14：**只认"本地在监听"**。原来只找 `:7788 ` 这个字符串，结果我这台机器
rem 只要跟 NAS 上的记忆库有一条 TIME_WAIT / ESTABLISHED 连接（形如
rem `TCP 198.51.100.11:11979  198.51.100.10:7788  TIME_WAIT`），就以为本地 7788 被占了，
rem 于是一路跳到 7794——服务其实完全能起在 7788。判据必须是"这一行带 LISTENING"。
rem 括号块里不能用管道（老坑），所以先落文件、再两次 findstr。
netstat -ano > "%TEMP%\mnemo-net.txt" 2>&1
set "PORT="
for %%P in (7788 7790 7792 7794 7796 7798) do (
  if not defined PORT (
    findstr /C:":%%P " "%TEMP%\mnemo-net.txt" > "%TEMP%\mnemo-p.txt" 2>&1
    findstr /C:"LISTENING" "%TEMP%\mnemo-p.txt" >nul 2>nul
    if errorlevel 1 set "PORT=%%P"
  )
)
rem 2026-12-14：六个端口全被占时原来静默兜底到 7788，用户只会看到"30 秒没起来"，
rem 根本不知道为什么。这里明确告诉他"六个都试过了"，并且把端口占用写进诊断。
set "ALLBUSY="
if not defined PORT (
  set "PORT=7788"
  set "ALLBUSY=1"
  echo [注意] 7788 到 7798 这六个端口全被占用，我仍然试一次 7788。
  echo        起不来是正常的——先把占着端口的程序关掉；要换端口就在命令行里
  echo        手动起：runtime\python.exe scripts\run_local.py --port 7800
  echo.
)
rem 2026-12-14：换了端口却不说一声，用户看到地址是 7790 会以为哪里出错。
rem 这里明确告诉他是 7788 被别人占着，现在用的是哪个。
if defined ALLBUSY goto :noswap
if "%PORT%"=="7788" goto :noswap
echo [注意] 7788 被别的程序占着，这次改用 %PORT%（下面地址里的端口就是这个）。
echo.
:noswap

echo [2/2] 正在启动，等它就绪（最多约 30 秒，第一次会慢一点）...
echo.

rem 2026-12-14：原来直接 start python，服务的报错只进了那个最小化窗口，
rem 用户看不到、诊断报告里"日志尾"永远是空的。改成把输出落到 logs\server.log，
rem 起不来时报告里就有真话可说。
if not exist "logs" mkdir "logs"
rem 记下这次用的端口，"停止.bat"靠它找进程（别再去猜端口）。
> "logs\port.txt" echo %PORT%
start "记忆库服务 - 不要关这个窗口" /min cmd /c ""%PY%" scripts\run_local.py --host 127.0.0.1 --port %PORT% > "logs\server.log" 2>&1"

set "OK="
rem 2026-12-14：这里原来是"timeout 1 秒 + 每轮新起一个 python 探一次，循环 25 次"。
rem 实测服务自己 2.56 秒就起来了，但用户要走启动器就等 8~10 秒——
rem 多出来的时间全在启动器里：每轮 python 冷启动 0.3 秒起步（首次还要被 Defender 扫一遍），
rem 而且第一拍必然先白等 1 秒。现在改成"一个 python 进程里轮询"（scripts\wait_ready.py，
rem 0.2 秒一拍），就绪就立刻开浏览器。wait_ready.py 还多一道判据：/health 必须回 schema，
rem 免得 7788 被别的服务占着时被误判成"记忆库已就绪"。
"%PY%" scripts\wait_ready.py --port %PORT% --timeout 30 --quiet >nul 2>nul
if not errorlevel 1 set "OK=1"

if defined OK (
  echo 启动成功，正在打开浏览器...
  start "" "http://127.0.0.1:%PORT%/?token=%TK%"
) else (
  echo 服务没能按时起来，正在生成诊断文件...
  goto :diag
)
echo.
echo   网页地址（复制到浏览器）：
echo   http://127.0.0.1:%PORT%/?token=%TK%
echo.
echo   * 这个黑窗口可以最小化，不要关。关了就停止服务了。
echo   * 想彻底停下来：双击本文件夹里的"停止.bat"。
echo   * 下次再用，还是双击本文件。
echo   * 你的数据都存在本文件夹的 data 目录里，备份就复制这个文件夹。
echo.
pause
exit /b 0

:diag
(
  echo === 记忆库诊断报告 ===
  echo 时间: %DATE% %TIME%
  echo 端口: %PORT%
  if defined ALLBUSY echo 端口状况: 7788-7798 六个端口全被占用，已兜底试 7788（起不来属预期）
  echo.
  echo --- 系统 ---
  ver
  echo.
  echo --- 端口占用（7788-7798 范围；有一条 LISTENING 就说明这个端口被别的程序占了）---
  rem 2026-12-13（0.6.44）：这里原先是 netstat -ano ^| findstr，在括号块里管道会失效，
  rem 实测打印出来的是 netstat 的帮助文本，最关键的一段等于空的（端口全占的场景正好需要它）。
  rem 改成先落文件再 findstr，已实测能列出 LISTENING 行。
  rem 2026-12-14：上一版把 TIME_WAIT / CLOSE_WAIT 也一起贴了，二十几行噪音把真正的
  rem LISTENING 埋掉了。只留 LISTENING（那才是"端口被占"的证据），两次落文件避开管道。
  netstat -ano > "%TEMP%\mnemo-net.txt" 2>&1
  findstr /C:":7788 " /C:":7790 " /C:":7792 " /C:":7794 " /C:":7796 " /C:":7798 " "%TEMP%\mnemo-net.txt" > "%TEMP%\mnemo-net6.txt" 2>&1
  findstr /C:"LISTENING" "%TEMP%\mnemo-net6.txt"
  if errorlevel 1 echo 这六个端口没有 LISTENING，不是被别人占着，请看下面的启动日志
  echo.
  rem 2026-12-14：这段是 cmd 的括号块，( ) 只用来分组。里面的 echo 千万别带半角括号，
  rem 实测 `echo (…)` 的右括号会提前关掉整个块——报告只落了半截，头部全跑屏幕上去了。
  echo --- 文件检查 ---
  if exist "%PY%" (echo python.exe 存在) else (echo python.exe 缺失！)
  if exist "models\model_quantized.onnx" (echo 模型存在) else (echo 模型缺失)
  if exist ".env" (echo .env 存在) else (echo .env 缺失)
  echo.
  echo --- 启动日志尾 ---
) > "诊断报告.txt" 2>&1

rem 2026-12-14：服务自己的输出现在落在 logs\server.log（启动器把它重定向了），
rem 优先贴这份——它才是"为什么起不来"的原话；mnemo.log 是应用侧日志，留着一起贴。
rem 坑：server.log 是 UTF-8，而本报告是 chcp 936 写出来的 GBK，直接 type 会半份乱码。
rem 所以先用 python 转一份 GBK 副本（只留最后 40 行，顺便把 token 打码——
rem 这报告是要发给别人的，不该带着访问密码走）。
if exist "logs\server.log" "%PY%" -c "import re;t=open(r'logs\server.log','rb').read().decode('utf-8','replace');t=re.sub(r'token=[0-9a-f]{8,}','token=***',t);open(r'logs\server_gbk.txt','wb').write('\n'.join(t.splitlines()[-40:]).encode('gbk','replace'))" 2>nul
if exist "logs\server_gbk.txt" (type "logs\server_gbk.txt" >> "诊断报告.txt") else (type "logs\server.log" >> "诊断报告.txt" 2>nul)
if exist "logs\server_gbk.txt" del "logs\server_gbk.txt" >nul 2>nul
type "logs\mnemo.log" >> "诊断报告.txt" 2>nul
echo.>> "诊断报告.txt"
echo 已生成"诊断报告.txt"。把它发给技术支持，能直接看出问题在哪。>> "诊断报告.txt"
echo.
echo [没能启动] 已生成 诊断报告.txt
echo 先看 诊断报告.txt 里"端口占用"那段：如果 7788 / 7790 / 7792 里有一行带 LISTENING，
echo 说明那个端口被别的程序占了——把它关掉（或重启电脑）再双击本文件。
echo 如果那段是空的，那多半是杀毒软件拦了 runtime\python.exe，把它加白名单再试。
echo 把 诊断报告.txt 发给技术支持即可。
echo.
pause
exit /b 1

:broken
echo.
echo [文件不全] 找不到 runtime\python.exe
echo 请重新解压一次完整压缩包，不要只复制其中几个文件。
echo.
pause
exit /b 1
'@

$stop = @'
@echo off
chcp 936 >nul
title 记忆库 - 停止
cd /d "%~dp0"

echo ==========================================
echo    记忆库 - 停止服务
echo ==========================================
echo.

rem 2026-12-14：以前想停只能去任务栏找那个最小化的黑窗口，不好找。
rem 这里读启动时写下的端口，只停"那个端口上、且是 python.exe"的进程。
set "PORT="
if exist "logs\port.txt" set /p PORT=<"logs\port.txt"
if not defined PORT set "PORT=7788"

set "PIDX="
for /f "tokens=5" %%A in ('netstat -ano ^| findstr /C:":%PORT% " ^| findstr /C:"LISTENING"') do set "PIDX=%%A"

if not defined PIDX (
  echo 没有找到在 %PORT% 上跑的记忆库，可能已经停了。
  echo.
  pause
  exit /b 0
)

rem 安全线：端口对上了，还要求映像名是 python.exe，才动手杀。
tasklist /FI "PID eq %PIDX%" /FI "IMAGENAME eq python.exe" | findstr /C:"python.exe" >nul
if errorlevel 1 (
  echo %PORT% 端口上的进程（PID %PIDX%）不是 python.exe，为安全起见不动它。
  echo 请手动关掉标题是"记忆库服务"的那个最小化窗口。
  echo.
  pause
  exit /b 1
)

taskkill /PID %PIDX% /F >nul 2>nul
if errorlevel 1 (
  echo 停止失败（可能需要管理员权限）。请手动关掉"记忆库服务"那个窗口。
) else (
  echo 已停止：端口 %PORT%，进程 %PIDX%。
  echo.
  echo 数据都还在本文件夹的 data 目录里，下次双击"启动.bat"接着用。
)
echo.
pause
'@

$readme = @'
记忆库 · 写给第一次用的人
================================

【它是什么】
  一个装在自己电脑上的"记忆本"。你把事情说给它，它记下来；
  以后你问，它按意思找回来。数据只在这台电脑上，不上网。

【怎么用】
  0. 解压出来是一个叫 mnemo-win64 的文件夹，进去再双击（别在压缩包里直接点，
     也别把里面的文件挑出来单独放，那样分不清哪个是入口）
  1. 双击"启动.bat"（这台电脑不需要装 Python，包里已经是完整的）
  2. 等十来秒——第一次启动最慢（要建库、载模型），之后几秒就好；
     好了浏览器会自己打开一个页面
  3. 页面没自动打开，就把黑窗口里那行"网页地址"复制到浏览器
  4. 用完想关：双击"停止.bat"（或关掉那个叫"记忆库服务"的最小化窗口）
     ——只是最小化黑窗口的话，服务还在跑，下次双击不会再起一份，直接开页面

【换端口】
  7788 被别的程序占着时，会自动改用 7790 / 7792 …，黑窗口里会写明这次用的是哪个端口。

【第一次可能遇到】
  * 出现蓝色"Windows 保护了你的电脑"：点"更多信息"→"仍要运行"
  * 杀毒软件报警：把这个文件夹加入信任（它只是本地程序，不联网）
  * 浏览器提示不安全：点"高级"→"继续访问"
  * 起不来：文件夹里会多出一个"诊断报告.txt"，把它发给技术支持

【数据在哪】
  本文件夹里的 data 文件夹。备份 = 整体复制这个文件夹。
  换电脑 = 把整个文件夹拷过去，双击启动.bat 就行。

【换了新版本，旧的记忆还在吗】
  在，但不在新文件夹里——新版解压出来是一个空目录，旧记忆还在旧目录的 data 里。
  三步搬过去：
    1. 先双击旧目录的"停止.bat"把服务关掉（服务在跑时复制，拷出来的库可能是坏的）
    2. 把旧目录里的 data 整个文件夹，复制进新目录，覆盖新目录里那个空的 data
    3. 再双击新目录的"启动.bat"
  不搬不会丢，只是新版看不到旧记忆，别以为丢了又去新建一个库。

【忘了密码 / 打不开】
  删掉本文件夹里的 .env 文件，再双击 启动.bat，会重新生成一个。

【想让它更聪明（可选）】
  默认不联网、不调用任何外部模型，纯本地。
  如果你有自己的模型接口，可以在 .env 里填 MNEMO_LLM_URL 等几项，
  记忆会自动分类、去重、摘要。不填也完全能用。
'@

# bat 必须 GBK + CRLF（cmd 的中文环境），说明文件同样
[System.IO.File]::WriteAllText((Join-Path $pkg "启动.bat"), ($bat -replace "`r?`n", "`r`n"), [System.Text.Encoding]::GetEncoding(936))
[System.IO.File]::WriteAllText((Join-Path $pkg "停止.bat"), ($stop -replace "`r?`n", "`r`n"), [System.Text.Encoding]::GetEncoding(936))
[System.IO.File]::WriteAllText((Join-Path $pkg "使用说明.txt"), ($readme -replace "`r?`n", "`r`n"), [System.Text.Encoding]::GetEncoding(936))

# 版本标记：让用户和支持者都能对上是哪一版
# 产品版本从唯一真源 mnemo/version.py 读（2026-12-12 起不再有第二处版本号）
$verPy = Join-Path $PSScriptRoot "mnemo\version.py"
$productVer = if (Test-Path $verPy) {
    $m = Select-String -LiteralPath $verPy -Pattern 'VERSION\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($m) { $m.Matches[0].Groups[1].Value } else { '未知' }
} else { '未知' }
$verFile = Join-Path $pkg "版本.txt"
$lines = @(
    "包名      : $name",
    "产品版本  : $productVer",
    "打包时间  : $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
    "代码版本  : $(if ($head) { $head } else { '未知（非 git）' })",
    "工作区    : $(if ($dirty) { '有未提交改动' } else { '干净' })",
    "Python    : 3.13.7 embeddable",
    "依赖      : $($PKGS -join ', ')",
    "模型      : bge-small-zh-v1.5 int8",
    "已瘦身    : 去掉 jieba 的 analyse/posseg/lac_small、pip/setuptools、hf_xet（运行时用不到）",
    "打包脚本  : 打包绿色版.ps1"
)
[System.IO.File]::WriteAllText($verFile, ($lines -join "`r`n") + "`r`n", [System.Text.Encoding]::GetEncoding(936))

# ---------- 4. 冒烟 ----------
Step "4/6" "冒烟（起服务 → health → 写一条 → 搜一条 → 停）"
# 先生成一次令牌：启动器是双击时才生成，但冒烟要带 token 才能写/搜
# 注意 gen_token.py 写的是"当前目录的 .env"，必须把工作目录设到包里，否则写到外面去了
$gt = Start-Process -FilePath (Join-Path $pkg "runtime\python.exe") `
    -ArgumentList "scripts\gen_token.py", "--write" `
    -WorkingDirectory $pkg -Wait -PassThru -NoNewWindow
if (-not (Test-Path (Join-Path $pkg ".env"))) { Say "  [失败] 生成 .env 失败，冒烟无法继续" -ForegroundColor Red; exit 1 }
$port = 7785
$proc = Start-Process -FilePath (Join-Path $pkg "runtime\python.exe") `
    -ArgumentList "scripts\run_local.py", "--host", "127.0.0.1", "--port", "$port" `
    -WorkingDirectory $pkg `
    -RedirectStandardOutput (Join-Path $Out "_smoke_out.log") `
    -RedirectStandardError  (Join-Path $Out "_smoke_err.log") `
    -PassThru -WindowStyle Hidden

$health = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try { $health = Invoke-RestMethod -Uri "http://127.0.0.1:$port/health" -TimeoutSec 2; break } catch { }
}
if (-not $health) {
    Say "  [失败] 30 秒内没起来" -ForegroundColor Red
    Get-Content (Join-Path $Out "_smoke_err.log") -Tail 30 -ErrorAction SilentlyContinue
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
    exit 1
}
Say "  health OK  embed=$($health.embed)  backend=$($health.vector_backend)"
if ($health.embed -notmatch "bge") { Say "  [警告] 模型没加载，退到 $($health.embed)" -ForegroundColor Yellow }

# 写一条 + 搜一条（验证整条链路，不只是"活着"）
try {
    $tok = (Get-Content (Join-Path $pkg ".env") | Where-Object { $_ -match "^MNEMO_TOKEN=" }) -replace "^MNEMO_TOKEN=", ""
    $h = @{ Authorization = "Bearer $tok"; "Content-Type" = "application/json" }
    $wb = '{"title":"冒烟","content":"打包冒烟测试：这台机器的内存是 64G。","kind":"fact","scope":"owner"}'
    $w = Invoke-RestMethod -Uri "http://127.0.0.1:$port/v1/memories" -Method Post -Headers $h -Body $wb -TimeoutSec 15
    $s = Invoke-RestMethod -Uri "http://127.0.0.1:$port/v1/search" -Method Post -Headers $h -Body '{"query":"内存多大","k":3}' -TimeoutSec 15
    Say "  写入 OK  id=$($w.id)"
    Say "  搜索 OK  命中 $($s.results.Count) 条"
    if ($s.results.Count -lt 1) { Say "  [警告] 搜不到刚写的那条" -ForegroundColor Yellow }
} catch {
    Say "  [警告] 写入/搜索失败：$($_.Exception.Message)" -ForegroundColor Yellow
}

if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

# 冒烟会把 data/.env 写出来，必须清掉再打包（.env.bak 里也有一个真令牌，漏了就随包发出去）
Remove-Item (Join-Path $pkg "data") -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $pkg ".env") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $pkg ".env.bak") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $pkg "诊断报告.txt") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $pkg "logs\*") -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $Out "_smoke_out.log"), (Join-Path $Out "_smoke_err.log") -Force -ErrorAction SilentlyContinue
Say "  冒烟产物已清理"

# ---------- 4.5 发行脱敏 ----------
# 2026-12-14 加。起因：准备把绿色包挂到 GitHub Release 时先扫了一遍，包里有真名
# （配偶姓名、人格名）、家里内网 IP（192.0.2.10）、Tailscale 地址（还写在启动.bat 里）、
# 本机路径 <repo>。源码仓那边有一套脱敏流程，绿色包这条腿一直没有，
# 一挂就是把这些东西跟着 97MB 一起公开出去。
# 这里在「冒烟完、压缩前」这一道做替换：只改包里的副本，主仓保持真实值。
# 替换完必须复扫，有残留就直接失败——宁可这一版打不出来，也不出一个半脱敏的包。
if ($SkipRedact) {
    Say "  -SkipRedact：跳过（出的是**未脱敏**包，禁止外发）" -ForegroundColor Yellow
} else {
    Step "4.5/6" "发行脱敏"
    # 2026-12-14：规则表从 _secrets\redact.json 读，不写在脚本里。
    # 原因：脚本本身会被同步进开源仓，规则里如果写着真名，等于用「脱敏表」把真名又发了一遍
    # （第一版就是这么翻车的：开源仓扫描报「家里人称呼 ×1」，命中位置是打包脚本自己的规则表）。
    $redactFile = Join-Path (Split-Path $PSScriptRoot -Parent) '_secrets\redact.json'
    if (-not (Test-Path $redactFile)) {
        Say "  [失败] 找不到脱敏表 $redactFile" -ForegroundColor Red
        Say "         没有这张表就不知道该脱什么，宁可不打包也不出未脱敏的包。" -ForegroundColor Red
        exit 1
    }
    $redact = @()
    $rj = Get-Content $redactFile -Raw -Encoding UTF8 | ConvertFrom-Json
    foreach ($r in $rj.rules) { $redact += , @([string]$r.from, [string]$r.to) }
    Say "  规则 $($redact.Count) 条（来自 _secrets\redact.json）"
    # 只处理要给人看的文本；runtime\ 是 Python 自带依赖（jieba 词典里天然有各种词）、
    # models\ 是二进制，都不能动。
    $scanFiles = Get-ChildItem $pkg -Recurse -File -Include *.py, *.md, *.txt, *.bat, *.json, *.ps1, *.yml, *.yaml, *.toml -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -notmatch '\\runtime\\|\\models\\' }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    # 2026-12-14：启动.bat / 停止.bat 是 GBK（cmd 默认代码页 936）写的，按 UTF-8 强读会
    # 一路出替换符，上一版的做法是「跳过」，结果启动.bat 注释里那句 Tailscale 地址原样留了下来，
    # 复扫当场逮住（这条闸的价值就在这：跳过一个文件就等于没脱敏）。按扩展名分编码。
    $gbk = [System.Text.Encoding]::GetEncoding(936)
    $touched = 0
    $skipped = @()
    foreach ($f in $scanFiles) {
        $isBat = $f.Extension -in @('.bat', '.cmd')
        $enc = if ($isBat) { $gbk } else { [System.Text.Encoding]::UTF8 }
        $raw = [System.IO.File]::ReadAllText($f.FullName, $enc)
        if ((-not $isBat) -and $raw.Contains([char]0xFFFD)) { $skipped += $f.FullName.Replace($pkg, ''); continue }
        $new = $raw
        foreach ($r in $redact) { if ($new.Contains($r[0])) { $new = $new.Replace($r[0], $r[1]) } }
        if ($new -ne $raw) {
            [System.IO.File]::WriteAllText($f.FullName, $new, $(if ($isBat) { $gbk } else { $utf8NoBom }))
            $touched++
        }
    }
    Say "  替换 $touched 个文件" + $(if ($skipped.Count) { "（$($skipped.Count) 个非 UTF-8 跳过：$($skipped -join ', ')）" } else { "" })
    # 复扫：残留一个都不许留
    $left = @()
    foreach ($r in $redact) {
        $hit = $scanFiles | Select-String -SimpleMatch -Pattern $r[0] -List -ErrorAction SilentlyContinue
        foreach ($h in $hit) { $left += "$($h.Path.Replace($pkg,'')) 含「$($r[0])」" }
    }
    if ($left.Count -gt 0) {
        Say "  [失败] 发行包仍有 $($left.Count) 处未脱敏：" -ForegroundColor Red
        $left | Select-Object -First 10 | ForEach-Object { Say "      $_" }
        exit 1
    }
    Say "  复扫通过：私人姓名 / 内网 IP / 本机路径 0 残留"
}

# ---------- 5. 压缩 ----------
Step "5/6" "压缩"
if ($NoZip) {
    Say "  -NoZip：跳过"
} else {
    Remove-Item $zipPath -Force -ErrorAction SilentlyContinue
    $sw = [Diagnostics.Stopwatch]::StartNew()
    # 用 .NET ZipFile 而不是 Compress-Archive：后者对 2171 个小文件要按对象逐个处理，
    # 实测 90MB 包要 3-4 分钟；ZipFile 走原生流，几秒。
    # 2026-12-14：包内改成带顶层目录 mnemo-win64\（实测同样 5.9 秒 / 70.7MB，无额外代价）。
    # 起因：原来包里没有顶层目录，用户用 7-Zip「解压到当前文件夹」会把两千九百个文件
    # 直接撒进下载目录，还不知道哪个是入口。CreateFromDirectory 没法指定顶层名，
    # 所以改成逐条加前缀。
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zipBase = "mnemo-win64"
    $zsw = [System.IO.Compression.ZipFile]::Open($zipPath, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        $rootPath = $pkg.TrimEnd('\')
        Get-ChildItem -LiteralPath $pkg -Recurse -File -Force | ForEach-Object {
            $rel = $_.FullName.Substring($rootPath.Length + 1).Replace('\', '/')
            [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $zsw, $_.FullName, "$zipBase/$rel", [System.IO.Compression.CompressionLevel]::Optimal)
        }
    } finally {
        $zsw.Dispose()
    }
    $sw.Stop()
    $mb = [math]::Round((Get-Item $zipPath).Length / 1MB, 1)
    Say ("  $zipPath  ({0:N1} MB，{1:N0} 秒)" -f $mb, $sw.Elapsed.TotalSeconds)
    $sha = (Get-FileHash $zipPath -Algorithm SHA256).Hash.ToLower()
    "$sha  $([System.IO.Path]::GetFileName($zipPath))" | Set-Content "$zipPath.sha256" -Encoding ASCII
    Say "  SHA256 $sha"

    # 2026-12-13（0.6.30）：包内条目断言。上面已经删过 .bak/.log，但那只是"发之前清一次"；
    # 这一行才是闸门——以后谁改了复制规则又把这俩带进来，打包当场失败，不会等到用户解压才发现。
    # 2026-12-13（0.6.38）：正则放宽到 `.bak-xxx` / `.orig-xxx`。起因：拆分脚本留的
    # `write_ops.py.bak-remember` 后缀不是 `.bak`，清理与断言双双漏过，96.8 MB 的包里就多了一条
    # 改前副本（解压体积对比发现）。现在 `*.bak*` 清、断言也认 `-[^/\]*`。
    $z = [System.IO.Compression.ZipFile]::OpenRead($zipPath)
    try {
        $bad = @($z.Entries | Where-Object { $_.FullName -match '\.(bak|orig|log)(-[^/\\]*)?$' } |
            ForEach-Object { $_.FullName })
        # 2026-12-14：另一种"不该出厂的派生文件"——git 仓库。实测包里混着 mnemo\.git
        # （388 个文件 / 3.6MB）：用户不需要，而且历史提交里还有改造前的私有文案
        # （脱敏只改工作区，改不了旧 commit）。这条断言专门盯它。
        $git = @($z.Entries | Where-Object { $_.FullName -match '(^|/|\\)\.git(/?|\\)(?!ignore)' } |
            ForEach-Object { $_.FullName })
    } finally {
        $z.Dispose()
    }
    if ($bad) {
        throw ("包里混进了派生文件（备份/日志），不许发布：" + ($bad -join ", "))
    }
    if ($git) {
        throw ("包里混进了 .git 仓库：" + (($git | Select-Object -First 5) -join ", ")) 
    }
    Say "  包内条目断言通过（无 .bak/.orig/.log 及其 -xxx 变体，无 .git）"

    # 2026-12-13（0.6.32）：第五把尺子——用包自己的 runtime 解压、起服务、写一条再搜回来。
    # 四把上线尺子量的是 NAS 容器（镜像里的代码），看不见"包里装了什么、能不能双击跑"。
    # 这一步只认产物：条目齐不齐、版本对不对、runtime 起不起得来、write→search 通不通。
    if (-not $NoVerify) {
        $vp = & (Join-Path $pkg "runtime\python.exe") (Join-Path $pkg "scripts\ops\verify_package.py") $zipPath 2>&1
        if ($LASTEXITCODE -ne 0) { throw "包级验收没过：`n$($vp | Out-String)" }
        Say "  包级验收通过（自带 runtime：health / write / search / 条目 / 版本）"
    } else {
        Say "  -NoVerify：跳过包级验收（不建议，发布前至少跑一次）"
    }
}

# ---------- 6. 汇总 ----------
Step "6/6" "完成"
$dirMb = [math]::Round(((Get-ChildItem $pkg -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB, 1)
Say "  目录  $pkg  ($dirMb MB)"
if (-not $NoZip) { Say "  ZIP   $zipPath" }
Say "  代码版本 $head"
Say ""
Say "下一步：把这个 ZIP 拷到一台干净的 Windows 机器，解压、双击 启动.bat，看能不能起来。"
Say "        起不来就把生成的 诊断报告.txt 拿回来。"

# 只在明确传了 -PruneBuilds 时清旧组装目录；一个都不传就什么都不动。
if ($PruneBuilds -gt 0) {
    $old = Get-ChildItem $Out -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^mnemo-win64-build-\d{8}-\d{6}$' -and $_.FullName -ne $pkg } |
        Sort-Object Name -Descending | Select-Object -Skip $PruneBuilds
    if ($old) {
        Say ""
        Say "== 清理旧组装目录（保留最新 $PruneBuilds 个）=="
        foreach ($d in $old) {
            $mb = [math]::Round(((Get-ChildItem $d.FullName -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum) / 1MB, 1)
            Say "  删除 $($d.Name)  ($mb MB)"
            Remove-Item $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
        Say "  共清理 $($old.Count) 个"
    }
}
