@echo off
chcp 936 >nul
title mnemo 记忆库
cd /d "%~dp0"

rem 注意：本文件是 GBK(cp936) 编码 + CRLF 换行，不要用 UTF-8 另存。
rem 原因：cmd 用 chcp 65001 解析 UTF-8 批处理时，会偶发吞掉含中文的行（实测吞掉过一行 echo）。

echo ============================================
echo   mnemo 记忆库 - 一键启动
echo ============================================
echo.

rem ---------- 1. 找一个能用的 Python ----------
if exist ".venv\Scripts\python.exe" goto :havevenv
where python >nul 2>nul
if errorlevel 1 goto :nopython

echo [1/4] 第一次运行，正在建虚拟环境（约 1-2 分钟，只做一次）...
python -m venv .venv
if errorlevel 1 goto :venvfail
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
if errorlevel 1 goto :pipfail
echo [2/4] 正在装依赖（约 1-3 分钟，只做一次）...
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
if errorlevel 1 goto :pipfail
goto :getmodel

:havevenv
set "PY=.venv\Scripts\python.exe"

:getmodel
set "PY=.venv\Scripts\python.exe"
if exist "models\model_quantized.onnx" goto :token

rem ---------- 2. 中文向量模型（下不下来都能用，只是搜得笨一点） ----------
echo [3/4] 正在下载中文向量模型（约 100MB，只做一次）...
echo       没网也能跳过：不装它照样能用，只是换个说法就搜不到了。
"%PY%" scripts\fetch_model.py --dest models --quantized yes
if errorlevel 1 echo       [提示] 模型没下成，先用降级模式启动。有网时重新双击本文件会自动补下。

:token
rem ---------- 3. 没有令牌就生成一个 ----------
if exist ".env" goto :readtoken
echo [4/4] 第一次运行，正在生成访问令牌...
"%PY%" scripts\gen_token.py --write >nul

:readtoken
set "TK="
for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
  if /i "%%A"=="MNEMO_TOKEN" set "TK=%%B"
)
if "%TK%"=="" (
  echo 令牌没读到，正在重新生成...
  "%PY%" scripts\gen_token.py --write >nul
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /i "%%A"=="MNEMO_TOKEN" set "TK=%%B"
  )
)

rem ---------- 4. 起服务，然后开浏览器 ----------
netstat -ano | findstr ":7788" | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
  echo [注意] 7788 端口已经有个程序在跑。
  echo        如果那不是记忆库，先把它关掉再双击本文件，否则浏览器打开的是别人。
  echo.
)
echo 正在启动服务，稍后会自动打开浏览器...
echo 这个窗口不要关，关掉就等于停掉记忆库。
echo.
start "mnemo 记忆库服务" "%PY%" -m scripts.run_local --port 7788
set "OK="
for /l %%i in (1,1,30) do (
  if not defined OK (
    timeout /t 1 /nobreak >nul
    "%PY%" -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:7788/health',timeout=1)" >nul 2>nul
    if not errorlevel 1 set "OK=1"
  )
)
if defined OK (
  start "" "http://127.0.0.1:7788/?token=%TK%"
) else (
  echo 服务 30 秒内没起来：看那个最小化的黑窗口里最后几行报错
)
echo 已打开浏览器。令牌同时存在 .env 里，忘了可以打开看。
echo 如果浏览器打不开，多半是 7788 端口被占了：把下面这个地址手动粘进浏览器试试。
echo   http://127.0.0.1:7788/?token=%TK%
echo.
pause
exit /b 0

:nopython
echo.
echo [没找到 Python]
echo 请先装 Python 3.10 以上版本：https://www.python.org/downloads/
echo 安装时一定要勾选 "Add Python to PATH"，装完重新双击本文件。
echo.
pause
exit /b 1

:venvfail
echo.
echo [虚拟环境创建失败]
echo 多半是 Python 装得不完整，或所在目录没有写入权限（别放在 C:\Program Files 下）。
echo.
pause
exit /b 1

:pipfail
echo.
echo [依赖安装失败]
echo 常见原因：网络连不上 PyPI。可以换国内镜像重试：
echo   .venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
echo.
pause
exit /b 1
