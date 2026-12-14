# 部署：PC 与 NAS 都能装

一套代码，三种装法。**同一个 `data/` 目录搬到另一台机器就能接着用**（记忆本体就是 `data/mnemo.db`）。

| 目标 | 需要 | 起服务 | 适合 |
| --- | --- | --- | --- |
| **PC / 笔记本（不装 Docker）** | Python 3.10+、约 200MiB 内存 | `python scripts/run_local.py` | Windows / macOS / Linux 都能跑，最省事 |
| **PC（有 Docker Desktop）** | Docker Desktop | `docker compose up -d` | 想跟 NAS 用同一套镜像、同一套配置 |
| **NAS（群晖 / QNAP）** | Container Station / DSM 的 Compose | `docker compose up -d` | 7×24 常开，家里其他设备都能连 |

三者的数据格式、接口、模型完全一致；换机器只是把 `data/` 拷过去。

---

## 一、PC：不装 Docker（推荐给 Windows 用户）

实测环境：Windows 11 + Python 3.13.16，`onnxruntime` 1.32、`sqlite-vec` 0.1.9 都有现成轮子，
不用编译、不用 VS Build Tools。macOS（Intel / Apple Silicon）、Linux 同理。

```powershell
# 1 拿代码
git clone https://github.com/masker-hash/mnemo.git
cd Z.mnemo

# 2 建虚拟环境并装依赖（首次约 3–5 分钟，主要在下 wheel）
#    requirements.txt 已包含"下模型/量化"要用的 huggingface_hub 和 onnx，一次装齐
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt        # Windows
# macOS / Linux: .venv/bin/pip install -r requirements.txt

# 3 生成令牌，写进 .env
.venv\Scripts\python scripts\gen_token.py --write

# 4 拿模型（约 24MB，int8）。不下也能起，但会退到 hash 兜底：
#    能跑、能搜到刚写的话，但"换个说法"就找不到——不是字面匹配，比那还弱一档
.venv\Scripts\python scripts\fetch_model.py --dest models --quantized yes

# 5 起服务（首次会自动建 data/ models/ logs/）
.venv\Scripts\python scripts\run_local.py
```

起完终端会直接印出四个可点链接（首页/面板/文字总览/健康检查），带令牌，不用自己拼。
不想看链接就看健康检查：`http://127.0.0.1:7788/health` 出现 `"ok": true` 就成了；
进 `/panel` 是图形面板，进 `/` 是 3D 星图（都要令牌）。
验收一条命令：`.venv\Scripts\python scripts\smoke_test.py --base http://127.0.0.1:7788 --token <令牌>`，
五项全 OK 即"装起来了"。

`run_local.py` 干的事很少：读 `.env` → 把 `data/models/logs` 默认指到当前目录 → 起 uvicorn。
想换目录/端口：`--data D:\mnemo-data --models D:\mnemo-models --port 7791`。

### 让局域网里别的设备也能连

默认监听 `0.0.0.0`，但**没设 `MNEMO_TOKEN` 时只放行 127.0.0.1**（这是故意的安全默认）。
所以：设了令牌 → 手机、别的电脑用 `http://<这台机器的 IP>:7788` 就能连。
Windows 首次监听会弹"防火墙是否允许"，选**允许专用网络**即可。

### 开机自启（可选）

Windows 用计划任务（`pythonw.exe` 不弹黑窗）：

```powershell
$py = (Resolve-Path .venv\Scripts\pythonw.exe).Path
$repo = (Get-Location).Path
schtasks /create /tn "Z.mnemo" /tr "`"$py`" `"$repo\scripts\run_local.py`"" /sc onlogon /rl highest
```

macOS 用 `launchd`、Linux 用 systemd 都是一行 `python scripts/run_local.py`，工作目录设成仓库根、`Restart=always`。
Linux 示例：

```ini
[Unit]
Description=Z.mnemo
After=network.target
[Service]
WorkingDirectory=/opt/Z.mnemo
ExecStart=/opt/Z.mnemo/.venv/bin/python scripts/run_local.py
Restart=always
[Install]
WantedBy=multi-user.target
```

### Windows 上已经修过的两个坑

- `memtrim.py` 原来只读 `/proc`，Windows 上内存日志全是 0、每轮还喊"malloc_trim 不可用"。
  现在走 `psapi.GetProcessMemoryInfo`（工作集＝RSS 等价量）和 `SetProcessWorkingSetSize`（归还工作集），
  实测日志 `占用 125MB`，与容器里 183MiB 同一量级。
- 数据目录**可以带中文**（实测 `F:\...\记忆库\data` 正常建库读写）。
  只有老工具 `pscp` 往中文路径传文件会失败——那是 pscp 的问题，不是服务的问题；传文件时先落 ASCII 临时目录再拷。

---

## 二、PC：有 Docker Desktop

跟 NAS 一模一样的步骤，只是不经过 Container Station：

```bash
cp .env.example .env          # 填 MNEMO_TOKEN
mkdir -p data models logs
python scripts/fetch_model.py --dest models --quantized yes   # 宿主机有 Python 就走这条
docker compose up -d
```

**宿主机没有 Python（群晖常见）**：镜像里已经带了 `scripts/`，起完容器再下模型即可，
不需要在 NAS 上装 Python：

```bash
docker compose up -d
docker compose exec mnemo python scripts/fetch_model.py --dest /models --quantized yes
docker compose restart mnemo
```

Windows / macOS 上 Docker Desktop 的绑定挂载权限模型和 Linux 不同，若容器**写不进 `data/`**
（日志报 `unable to open database file` / `Permission denied`），在 `.env` 里加一行：

```ini
MNEMO_UID=0
MNEMO_GID=0
```

compose 会以 root 跑容器，问题消失（隔离性略降，自用可接受）。
另外：`data/` 放在**本机物理盘**上（不要放 `\\wsl$`、不要放网络盘），SQLite 的 WAL 对网络盘不友好。

---

## 三、NAS（群晖 DSM / QNAP Container Station）

### 群晖

1. Container Manager → 项目 → 新增，来源选"从 `docker-compose.yml` 创建"，路径指向你上传的仓库目录。
2. 或者在 SSH 里：`cd /volume1/docker/Z.mnemo && sudo docker compose up -d`。
3. 群晖上绑定挂载的属主常是 `root`、权限 755，容器内的 uid 1000 写不进 → `.env` 加 `MNEMO_UID=0 MNEMO_GID=0`。

### QNAP（本项目的原生环境，2 核 / 1GiB 实测）

```bash
# 把仓库传到 NAS 某目录后
cd /share/container-data/Container/Z.mnemo
cp .env.example .env            # 填 MNEMO_TOKEN，加 MNEMO_UID=0 / MNEMO_GID=0
/share/container-data/.qpkg/container-station/bin/docker compose up -d
```

- 首次 `docker build` 约 6 分钟（384 秒里大半是下依赖 + 装 `libgomp1`），之后重建只看代码层。
  镜像里带 `scripts/`：QNAP/群晖没有宿主机 Python 时，用 `docker compose exec mnemo python scripts/fetch_model.py --dest /models --quantized yes` 下模型。
  （`libgomp1` 是 onnxruntime 的 CPU 后端依赖，slim 镜像里没有；缺它不会报错，只会静默退到 hash。）
- 1GiB 机器上 `mem_limit: 1g` 是硬上限，稳态 180–230MiB；跑评测这类批量任务会顶到 ~600MiB，
  别和别的重服务挤在同一台机器上。
- 模型目录可以挂只读（`./models:/models:ro`），容器不写模型。
- QNAP 自带的 compose 是 **v5.1.1-qnap3**，本文件的 `mem_limit`、`env_file`、相对路径都验证过。

---

## 四、换机器 / 备份

记忆本体只有一个文件：`data/mnemo.db`（外加 `data/` 下几个配置 txt）。迁移就三步：

```bash
# 旧机器
cp -r data /你的备份位置/
# 新机器：放回仓库的 data/ 目录，或指向别的路径
python scripts/run_local.py --data /你的备份位置/data
```

**备份**：停服务 → 拷 `data/mnemo.db`（WAL 未落盘时直接拷可能缺尾部，稳妥做法是拷 `mnemo.db` + `mnemo.db-wal` + `mnemo.db-shm` 三个文件，或者用 `sqlite3 mnemo.db ".backup 备份.db"`）。
`models/`、`logs/` 不用备份，前者可重下，后者是日志。

`data/llm.json`、`data/embed.json` 是面板里换模型时写的，**建议一起备份**：它们只有几行，丢了不影响记忆本体，只是要把模型重新选一次。

---

## 五、换模型（不用改任何文件）

打开面板 → 顶部「模型」页签：`http://<地址>:7788/panel?view=model`

### 语言模型（线上 / 线下）

| 你想要的 | 点哪个预设 | 要填什么 |
| --- | --- | --- |
| 本机跑、不出网 | Ollama / LM Studio / llama.cpp | 只填模型名；地址预设已填 `127.0.0.1` |
| 局域网另一台机器 | vLLM | 把地址换成那台机器的内网 IP |
| 租一个（国内） | DeepSeek / 通义千问 / 智谱 / 硅基流动 / Kimi | 贴自己的 API Key（只存在 `data/llm.json`，不回显） |
| 租一个（国外 / 聚合） | OpenAI / OpenRouter | 同上，需要能连出去的网 |

三步：`测试连接`（会真发一次最小请求，错了直接告诉你"连不上/地址少了 /v1/密钥不对"）→ `拉取模型清单`（可选）→ `保存并立即生效`（**不用重启**，分诊/判重/摘要/提炼立刻用新模型）。

想整体关掉、一个外网请求都不发：点 `关闭模型（不出网）`，等价于在 `data/` 放一个 `llm_off` 文件；再点一次恢复。

部署时用环境变量配过模型也照样能用，优先级是：`data/llm_off`（总闸）> `data/llm.json`（面板保存的）> `MNEMO_LLM_*`（环境变量）。

### 向量模型（本地）

面板列出 `models/` 下每个可用模型（要求 `config.json` + `.onnx` + `tokenizer.json` 三件齐）、维度、体积，以及**换它要多久**：

- 维度一样：只把全库重编码一遍；
- 维度不同：删掉 `vec0` 索引表重建 + 全库重编码（14,000 条约 2 分钟；按每条约 8ms 实测估）。

换完在后台跑，页面显示进度。**别在重建中途换第二台模型**（会被拒），也别在重建时直接 kill 进程——重启后重新点一次即可，`memory.embedding` 是唯一真源，索引可以随时重建。

放新模型的办法：把整个模型文件夹拷进 `models/`（例如 `models/bge-base-zh-v1.5/`），点「重新扫描目录」。面板只认本机能推理的目录，缺文件不会让你点。

### 线上向量模型（可选，会外发正文）

面板最下面那块**红框**。它把记忆正文发出去换向量，所以默认关闭，且要三道门才开：

1. 填地址/模型/密钥 → 点 `试一条（拿维度）`。这一步只发一句固定测试文本，不碰你的记忆；返回维度与延迟。
2. 勾选「我知道并同意：这条库里的正文会发给上面这个服务商」。
3. 确认词手输 `同意外发`，再点 `开通并重建`。

服务地址就是 OpenAI 兼容的 `/v1`，例如：

| 服务 | 地址 | 常见模型 |
| --- | --- | --- |
| 硅基流动 | `https://api.siliconflow.cn/v1` | `BAAI/bge-m3` |
| OpenAI | `https://api.openai.com/v1` | `text-embedding-3-small` |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `embedding-3` |
| 自建 vLLM | `http://<内网IP>:8000/v1` | `bge-m3` |

代价与边界（面板里也写了）：正文会离开这台机器；标题/标签/作用域/来源不发；断网或额度用尽时检索退化成字面匹配，不崩但变笨；切回本地要点上面那张表的「换用它」，会全库重编码一次。

---

## 六、排错对照

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `pip install` 卡住 / 超时 | 国内访问 PyPI 慢 | `pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple` |
| `fetch_model.py` 下不来 | HuggingFace 直连失败 | `HF_ENDPOINT=https://hf-mirror.com` 后再跑；或手动把 `model.onnx`、`tokenizer.json`、`config.json` 丢进 `models/` |
| `health` 里 `vector_backend` 不是 `sqlite-vec` | 该 Python 版本没装到 `sqlite-vec` | 不影响用：自动退到 numpy 精确扫描，只是慢一点、吃内存；换 3.12 或装预编译轮子可恢复 |
| 容器起不来，日志 `unable to open database file` | 绑定挂载权限 | `.env` 加 `MNEMO_UID=0 MNEMO_GID=0` |
| `curl` 在局域网机器上 401 | 没带令牌 | 请求头加 `Authorization: Bearer <MNEMO_TOKEN>`；或换 owner 口径头 |
| 端口被占用 | 7788 已被别的服务用了 | `.env` 设 `MNEMO_PORT=7790`（compose 和 run_local 都认） |
| 内存吃满被杀 | 批量任务 + 1GiB 上限 | 调 `MNEMO_MEM_LIMIT=2g`（PC），或错开跑评测 |

---

## 七、实测记录（2026-12-12，0.6.2）

这一节只写真跑过的结果，跑不通的不写。**目的**：让"给外行用"这件事有据可查，而不是"应该能跑"。

**A. 源码路径（模拟一个只有 Python 3.13 的机器）**
把仓库复制到空目录（去掉 `.git`/`.venv`/`data`/`models`），然后照 `启动.bat` 的四步手工走一遍：

| 步骤 | 结果 |
| --- | --- |
| `python -m venv .venv` | 通过（Python 3.13.16） |
| `pip install -r requirements.txt`（清华源） | 通过，10 个依赖全装上，`import fastapi/uvicorn/numpy/onnxruntime/tokenizers/onnx/sqlite_vec/jieba` 全绿 |
| `scripts/gen_token.py --write` | 自动写出 `.env` 的 `MNEMO_TOKEN`，无需人工干预 |
| `scripts/fetch_model.py --dest models --quantized yes` | 通过，23MB `model_quantized.onnx` + `tokenizer.json` + `config.json` |
| `python -m scripts.run_local --port 7791` | 起来，`/health` 返回 `version=0.6.2 schema=20`，db 落在本地 `data/mnemo.db` |
| 写入一条 + 检索 | 「我的备用钥匙放在玄关第二个抽屉」→ 问「备用钥匙在哪」命中第 1，`sim=0.6451` |

**B. 绿色包路径（目标是给完全不装 Python 的人）**
`pwsh -File 打包绿色版.ps1 -ModelDir <模型目录>` 一条命令出包：

- 产物：`dist/mnemo-win64-20261212.zip` **95.8 MB**（内含 embeddable Python 3.13 + 8 个必需依赖 + 预置模型，不需要用户机器上有 Python 或 VC 运行库）
- 打包脚本第 4 步自带端到端冒烟：起服务 → `health OK embed=bge-small-zh-v1.5-int8 backend=sqlite-vec` → 写一条 → 搜一条命中 → 停服务 → 清理产物
- ZIP 的 SHA256：`a57d695f973f64c4c5b4a22c4e767404f84318dad6c855bafe729e6c1da40899`
- 对应代码版本：`719b5c2`（0.6.2）
- ⚠️ 上面这三行是 **2026-12-12 的历史记录**，已被 12-14 的两轮改动取代，数码别再引用。当前数字见下面「2026-12-14 更新」。

**2026-12-14 更新（瘦身 + 启动器收口）**：包从 **96.9 MB 降到 74.3 MB**、文件数从 3792 降到约 2700。
砍掉的全是运行时用不到的东西：`jieba\analyse` / `jieba\posseg` / `jieba\lac_small`（只做分词，
TF-IDF 词表、词性、字向量一个都不用，29 MB）、`pip` / `setuptools` / `_distutils_hack`（包内不再装任何东西，
8.6 MB）、`hf_xet`（只在从 HuggingFace 下载模型时用，绿色包模型已预置，9.7 MB）。
打包脚本在删完之后**必须**用包内 python 跑一次 `import ... + jieba.lcut('记忆库检索提速方案')` 自检，
自检不过就当场中止，不留半成品包。启动器这一侧的验收场景见 README（端口冲突、已在运行、停止脚本）。

**2026-12-14 再更新（去掉包内 `.git`，当前数字以此为准）**：包 **70.7 MB**，条目 2926 个，
代码版本 `a42791c`（`dist\mnemo-win64-20261214.zip.sha256` 里是这一版的实际 SHA——每重打一次都会变，
文档不追着抄，验包时以旁边那个 .sha256 文件为准）。
上一版 74.3 MB 的包里藏着 `mnemo\.git`（388 个文件 / 3.6 MB，评测站子仓的历史，旧提交里还留着
改造前的私有文案），已从出厂包里删掉并加了断言。实测：解压 22 秒，解压后第一次双击到 `/health`
通 **9.9 秒**（同一台机连测在 7.4~9.9 秒之间抖，别拿单次当回归依据）。`使用说明.txt` 因此不再写"等 5 秒"这类固定秒数（会让人以为失败去点第二次），
`scripts/test_launcher_template.py` 里加了断言盯这条和"不需要装 Python"必须写明。

**同一个版本的另一个改动：包里加了顶层目录 `mnemo-win64\`。** 之前包里是散文件，用户用 7-Zip
「解压到当前文件夹」会把两千九百个文件直接撒进下载目录，还看不出哪个是入口。加了顶层目录后
「解压到当前文件夹」只多出一个文件夹。验收脚本 `verify_package.py` 会先剥掉这层前缀再查关键条目
（不剥就假红），并把「只看条目名」的部分抽成纯函数 `inspect_zip()`，由 `scripts/test_verify_package.py`
的 7 条断言钉住——闸门自己踩过的两个坑（条目数写成死数字 `>3000`、`/logs/` 宽松正则误伤
第三方目录）现在有单测兜着。

**还没验的一步**：把这个 ZIP 拷到一台**从没装过 Python 的 Windows** 上，解压、双击 `启动.bat`。
这一步只能在干净机器上验（本机装了 Python，无法排除"借了系统 Python"的可能）。
所以当前结论只到"包内自检通过"，对外口径应写"Windows 绿色包，解压双击"，不写"已在裸机验证"。

---

## 八、按 README 复刻一遍（外部用户视角，2026-12-12）

目的：不看内部笔记，只照着 README 的六行命令走，看会不会卡。做法是**从开源仓的代码复制到一个全新目录**
（`_pclab/readme-test`，不含 `.git`、`data`、`models`、`logs`），按 README 顺序执行，全程只用 README 里写的东西。

| 步骤（README 原文） | 结果 | 耗时 |
| --- | --- | --- |
| `python -m venv .venv` | 通过，3.13.16 | 秒级 |
| `.venv\Scripts\pip install -r requirements.txt` | 通过，34 个包，`jieba` 现场编译 wheel 也成功 | 0.9 分钟（pip 有缓存；无缓存约 3–5 分钟） |
| `.venv\Scripts\python scripts\gen_token.py --write` | 写出 `.env` 的 `MNEMO_TOKEN`（32 位） | 即时 |
| `.venv\Scripts\python scripts\fetch_model.py --dest models --quantized yes` | 23MB `model_quantized.onnx` + `tokenizer.json` + `config.json` | 0.1 分钟 |
| `.venv\Scripts\python scripts\run_local.py`（换成 `-m` 起，端口 7793） | `/health` → `version=0.6.2 schema=20`，backend `sqlite-vec` | 约 20 秒内可访问 |
| `scripts/smoke_test.py --base ... --token ...` | **五连全绿**：health / write / search / read / delete | 秒级 |

结论：README 六行在"干净目录 + 新 venv"下**确实跑得通**，自带冒烟脚本给外部用户一个"装完先验"的动作。

**注意这里仍不是"裸机"**：本机有系统 Python，验证的是"新 venv 从零装"，排除不了"系统里有编译器/Python"的影响。
比绿色包那一步轻，但仍属"本机验证"。真要给外部用户"保证可用"的说法，还得靠那台干净机器。


## 模型端限流（429/503）怎么处理：冷却闸

**症状（线上实测，2026-12-14）**：`docker logs mnemo --since 30h | grep -iE "profile|extract"` 里
06:26~06:31 连着几十行 `HTTP Error 429: Too Many Requests`，同时出现
`profile extract failed twice` 和 `queue <sid> dropped after 5 tries`。

**为什么原来会越修越糟**：旧逻辑是「1 秒后再打一次」，而提取队列一轮跑 3 个会话、每个失败还各重试一次；
429 的冷却是按时间算的，这么打只会让窗口一直不结束。连中 5 次后队列行被删（水位没推进，夜跑能捡回，
但白天这几段对话的抽取就没了）。画像抽取又挂在写路径上，重试期间写请求陪着等。

**现在的做法**：`mnemo/ratelimit.py` 只记一个冷却截止时间。
- 所有模型调用前先 `guard()`，冷却期内直接抛 `RateLimited`，不打网络；
- `extract_v2._llm()` 遇 429/503 记 `Retry-After`（没有就 5 秒）并抛 `RateLimited`；
  其余异常仍按原来的「1 秒后重试一次」走，别顺手改掉；
- `consume_queue_once` 收到 `RateLimited` 就**本轮先停**：`tries` 不加、队列行不删、水位不推进；
- `profile` 同样跳过，并单独计 `rate_limited`（不算失败，别混进 `fail`）。

**上线动作**（与「纯等价改动」不同，必须重启）：
1. `pscp` 三个文件（`ratelimit.py` 是新文件，`extract_v2.py`、`profile.py` 有改动）到 `/share/homes/ZG/tools/`；
2. `docker cp` 进 `mnemo:/app/mnemo/`，**在容器里** `docker exec mnemo md5sum ...` 与本地对比；
3. `docker restart mnemo`，等 `/health` 回来；
4. 验证新代码真生效：容器内 `docker exec mnemo python -c "import mnemo.ratelimit as r; print(r.DEFAULT_WAIT)"`，
   以及 `/health` 的 `profile_extract` 里出现 `rate_limited` 键（老版本没有这个键）。

**观测**：`/health` → `profile_extract.rate_limited` 涨了就说明模型端在限流；此时别去改代码，
先看模型网关那边是不是被打满了。
**两个补丁（同一天，上线后从日志里看出来的）**：
- 冷却期里**队列连表都不查**。消费线程 15 秒一拍，原先是每拍都进循环、每行各撞一次闸，
  线上实测每分钟刷 4 行 INFO + 一次无用 DB 查询；现在在函数入口看 `remaining()`，>0 就直接返回，
  日志压到 debug（正常 INFO 级别下一条都不出）。
- `/health` 加 `llm_cooldown_s`：冷却还剩几秒。它一直在涨，说明模型网关那边被打满
  （2026-12-14 实测是 `ai-magpie` 上的 `trae-cn/deepseek-v4.1-flash-max` 配额），
  这时候别改本地代码，去看网关。
## 模型降级链：主模型被限流就换一个（2026-12-14）

冷却闸只让服务"不再自残"，产能还是零——线上主模型 `trae-cn/deepseek-v4.1-flash-max`
的 429 是一天里持续的，`Retry-After` 给 120 秒。补的做法是候选模型链：

- 候选清单读 **`/data/llm_models.json`**，格式 `{"models": ["group/never-stuck"]}` 或纯数组；
  **改文件即生效、不用重启容器**（env 是容器启动参数，改不了）。
- 调用顺序：主模型 → 候选 1 → 候选 2…，429/503 就换下一个，**同一轮里换**；
  全部被限流才记冷却（取最晚的 `Retry-After`）并抛 `RateLimited`。
- 代码在 `mnemo/llmfallback.py`，取数（`extract_v2._llm`）、画像（`profile.extract_facts`）、
  提炼（`distill._ask`）三处都走它。
- **提炼那边的旧逻辑会"一次 429 就判死"**（`self._dead = True`，进程内不再提炼）。
  现在限流只跳过本轮，不改死亡状态。

实测（NAS 上）：`group/never-stuck` 1.3 秒返回、抽取提示词能给出合法 JSON 数组；
`group/free-fallback` 直接 429（1502 秒），别拿来当候选。

**同批修掉的两个真 bug**（都是线上日志揪出来的）：
1. `mem_alias` 从来没更新过。`write_ops.py` 里 `(mid_row or {}).get("id")` 对 `sqlite3.Row`
   用 `.get` 直接 AttributeError，被"老库没这张表"的兜底吞成一行 WARNING
   （`alias index failed: 'sqlite3.Row' object has no attribute 'get'`）。
   改成 `mid_row["id"]`。修完写一条记忆，日志里这条 WARNING 归零。
2. 事实抽取失败就永久丢（写路径上没有队列可捡）。新增 `profile_backlog` 待办表：
   抽失败记 memory id，后台每拍补抽 2 条，冷却期内整轮跳过，连败 3 次落定删除。
   `/health` 的 `profile_backlog` 是积压条数。
**老记忆的 alias 回填**（`scripts/backfill_alias.py`）：写路径修好后只管新记忆，
老库实测 2608 条 active 里只有 100 条有 alias。脚本按正文「问法：…」声明重建：

```
python scripts/backfill_alias.py           # 只报告
python scripts/backfill_alias.py --apply   # 真写（先删后插，幂等）
```

线上跑完：153 条记忆、793 个问法；`mem_alias` 817 行 / 162 条 mid。
**过滤是必须的**——`_declared_questions` 只要求「问法」后 14 字内有冒号，
正文里随口提到的句子也会被切成长串散文（第一版没过滤就灌进去过
`**Q58 从「完全查不到」升到第 8 名**` 这类），脚本用白名单（只留中文/字母/数字/空格/问号/短横线、2~24 字）再收一道。
验收：拿一条声明问法当检索词，对应记忆排第一（3.24 分，第二名 0.95）。
**粘性（2026-12-14 同批）**：主模型被限流、换到候选并成功之后，`llmfallback` 记住这个候选
10 分钟（`PREFER_SEC`），这期间先打它，省掉每次调用陪一次 429；主模型一旦成功一次就把偏好清掉，
回到"先打主模型"。`/health` 的 `llm_preferred` 就是它：空串＝主模型，非空＝当前先打谁。
日志里限流那行也带上当时偏好（`当前偏好=-`），便于判断到底有没有生效。

**CI 的端口预检（同批）**：`ci_local.ps1` 开跑前先看目标端口有没有 `LISTENING`。这台机上别的活
会占 7791（实测是题库的 `collect_server`），原来照样起服务、再冒烟打到别人身上：health 回了个
不相干的 JSON、write 404，报出来像"记忆库坏了"，还白跑 40 秒单测。现在 5 秒内失败并打印占用进程的命令行。
## 四处 LLM 调用点收进降级链 + 超时也换候选（2026-12-14）

**收口**：`judge.llm_verdict`（判官）、`absent.review`（缺席复核）、
`GrowthEngine._llm_summary`（巩固/提炼）、`write_ops` 白板分诊，原来各自
`urllib.request.Request` + `urlopen`，绕开冷却闸与候选切换。现在四处统一 `llmfallback.post`，
`RateLimited` 单列一支：判官记 `_last_judge_fail="rate_limited"`、缺席返 `skip/rate_limited`、
巩固只跳过本轮（**不再** `_llm_dead=True` 把整轮巩固打死）。
分诊尤其重要：整批 429 会回落规则路径，碎话全推进待审池。

**超时也必须换候选**：原逻辑只在 429/503 换，超时直接抛 → 短超时形同虚设。
线上实测同一条判官提示词：主模型 `trae-cn/deepseek-v4.1-flash-max` 24.6 秒，
候选 `group/never-stuck` 3.5 秒直接给出 `{"verdict":"duplicate"}`。现在 `llmfallback.post`
对 `socket.timeout/TimeoutError` 与 `URLError` 同样换下一个候选。
**坑**：`HTTPError` 是 `URLError` 的子类，分支顺序错了就会把 429 当"连接异常"处理，
`Retry-After` 不再记冷却（单测 `test_429_raises_ratelimited_not_generic_retry` 会红）。

**线上观测（当日实测，网关侧不稳）**：主模型同一条"只回一个 JSON"的极简提示词要 33.6 秒，
另一次同模型 4.15 秒但返回空 content；候选 2.7–3.5 秒。也就是说限流不是唯一麻烦，
"主模型慢/空回"同样常见，这正是必须保留候选的原因。判官默认 6 秒超时下，
现在会由候选在 3 秒左右给出答案，比原来 6 秒必失、`judge_unknown` 记一笔要好。

**验证口径**：`scripts/test_ratelimit.py`（17 条）新增 `CallSiteRoutingTest` 四条
（判官/absent/巩固三处路由 + 限流语义）、FallbackTest 两条（超时换候选、全候选超时仍抛）。
上线后容器内直调 `judge.llm_verdict` 应返回 verdict 或 `rate_limited`，不再出现裸 `timeout`。

## 网关"来回换谁卡"：沉底惩罚 + 整轮预算（2026-12-14 同日第二批）

**现象**：同一网关上的两个模型在几分钟内互换健康状态。08:12 主模型 429、候选正常；
08:16 候选 45 秒超时、换回主模型；08:18 主模型又 429；08:20 主模型 3.0 秒正常、
候选 30 秒超时。也就是说"哪个模型能用"每 1~3 分钟就可能翻一次。

**沉底惩罚**（`llmfallback._DEMOTE`）：某个模型连续 2 次传输层失败（超时/连不上）
就排到候选末尾，处罚窗口 **180 秒**（早先设的 600 秒会在模型已经恢复后继续把它排最后，
实测这个抖动周期就是 1~3 分钟）。成功一次立刻清除。它仍留在链尾，真没人可用还会试。
`/health` 的 `llm_demoted` 列出正在挨罚的模型。

**整轮预算**（`llmfallback.post(..., budget=)`）：`timeout` 仍是单候选，`budget` 是
所有候选合计的上限，每次尝试取 `min(timeout, 剩余)`，剩余不足 0.4 秒就抛上次的异常。
判官与缺席复核传 `budget=timeout`。实测意义：判官 `MNEMO_JUDGE_TIMEOUT_MS=12000`，
两个候选都卡时旧逻辑要等 24 秒才放弃，现在整轮 12 秒封顶——一次写入不会因为"想判一下"
而多等一个完整的超时时长。
抽取（90 秒/候选）与巩固（60 秒）没加 budget：那是要产出的活，宁可等也不丢数据，
靠沉底惩罚把重复等待消掉（连续两次失败后就不再先撞它）。

## 根因：不是"网关限流"，是两个模型各有各的病（2026-12-14 第三批）

看 `docker logs ai-magpie`（网关容器）才看清：那批"失败"里有一半是我们自己掐的。

```
08:12 trae-cn/deepseek-v4.1-flash-max 429 after 449ms: Trae CN: requests have exceeded the quota
08:16 group/never-stuck on ark-cn-beijing-volces failed: 499 after 1m0.059s: the agent canceled the request
08:19 group/never-stuck on ark-cn-beijing-volces failed: 499 after 30.023s
```

- 主模型 `trae-cn/deepseek-v4.1-flash-max`：**配额打满**，持久 429，几毫秒就回，不是"慢"。
- 候选 `group/never-stuck`：实际落到 `ark-cn-beijing-volces`，**长提示词要 11~60 秒**；
  我们一超时断开，网关就记 499 "the agent canceled the request"。所以那批 499 全是本地超时造成的，
  不是网关坏了。

**换模型的依据是实测，不是猜**（容器内跑真任务：stage1 真抽取 + 判官冲突/重复/无关三情形）：

| 模型 | 真抽取 | 判官 |
|---|---|---|
| `agnes/agnes-3.0-flash` | 2.0s / 6 条 | 0.83 / 0.76 / 0.67s，三例全对 |
| `agnes/agnes-2.5-flash` | 2.6s / 7 条 | — |
| `kiro/deepseek-3.2` | 4.6s / 4 条 | 4.6s 可用（输出带 ``` 围栏） |
| `group/never-stuck` | **181s 超时** | 8.1 / 2.3(low_conf) / 3.2s |
| `joyclaw/DeepSeek-V4-Flash` | 18.9s 报错 | 1.7s 可用 |
| `zhipu/glm-5.3-flash`、`modelscope/Qwen3.8-Flash-Next` | 截断 / 11.5s | — |

### primary 覆盖（`/data/llm_models.json`）

主模型来自容器环境变量 `MNEMO_LLM_MODEL`，改它必须重建容器。现在同一份热加载文件也能接管第一顺位：

```json
{"primary": "agnes/agnes-3.0-flash",
 "models": ["agnes/agnes-2.5-flash", "kiro/deepseek-3.2"]}
```

- 环境变量那个模型不会丢，自动顺延到第二位（万一配额恢复还能用）。
- 写文件即生效（按 mtime 缓存），**不用重启**；`/health` 的 `llm_primary` 显示当前接管者。
- 纯数组格式仍然照旧（没有覆盖），老写法不用改。
- **坑**：`/health` 里 `st` 是 store 不是 settings，`store.data_dir` 是字符串、取不到路径，
  一开始 `llm_primary` 一直回空串，改成传 `settings` 才对。

改完实测（用真实 settings 走整条链）：判官 1.04s 给出 `conflict`，stage1 1.15s 抽出 3 条；
调度器的 distill 当轮 `made=3 skipped=0`（此前同类调用一律 429 跳过）。

### 换模型前先量：`scripts/bench_models.py`

凭感觉换模型会换错（同一模型 08:12 快、08:20 慢）。用这个脚本量"现在谁真能用"：

```
python scripts/bench_models.py --timeout 20                 # 内置候选池
python scripts/bench_models.py --models a,b,c --task stage1 # 只测抽取
python scripts/bench_models.py --json                       # 机读
```

容器里没有 `scripts/` 目录，cp 到 `/tmp` 再跑（`docker cp ... mnemo:/tmp/`）。
判定：抽取要给合法 JSON 数组且 ≥2 条带原文，判官三情形（冲突/重复/无关）要全判对。

2026-12-14 08:50 首轮结果：`agnes-3.0-flash` 抽取 2.3s/10 条、判官全对；`agnes-2.5-flash`
抽取 1.8s/7 条、判官全对；`kiro/deepseek-3.2` 判官全对但抽取 35.4s（同一模型半小时前只有 4.6s，
再次说明这个网关的抖动幅度）；`group/never-stuck` 判官判错一例。

顺带把这轮的策略调整记在这里：`judge.model` 政策从早已配额打满的 `trae-cn/deepseek-v4.1-flash-max`
改成 `agnes/agnes-3.0-flash`，`judge.timeout_ms` 从 20000 收到 **8000**（整轮预算同值）。
改法不用碰环境变量：`PUT /v1/policy/{key}?value=...`（value 是查询参数，不是 body）。
改完判官 0.74s 给出 `duplicate`。

端到端验收（当日）：写一条含"70.8 MB / 版本 6de5441"的记忆 → 12 秒内 `profile` 表出现
`mnemo 绿色包 / 内存 / 70.8 MB` 与 `mnemo 绿色包 / 版本 / 6de5441` 两行，`source_kind=extract`。

## alias 脏问法治理（2026-12-14）

症状：`mem_alias` 涨到 817 行，按白名单有 127 行是正文切片——`Q58 从「完全查不到」升到第 8 名`、
`昵称「面具」。 mjs 第19行`、`875 条问法逐条调 score(phrase`。这些片段永远对不上用户问句，
却会占满 alias 通道的 hard 档（那一档有分数下限），等于把无关记忆顶到第一位。

根因：`write_ops._index_questions` 把 `_declared_questions()` 的结果直接 `INSERT OR IGNORE`
进 `mem_alias`，落表前没有任何过滤；而 `scripts/backfill_alias.py` 早就有 `_plausible`。
两处各拿一把尺子，于是写入路径天天在造新脏行。

改法：

1. `mnemo/alias.py` 新增 `plausible_phrase(phrase)` 作唯一尺子（2~24 字，只允许中文、ASCII
   字母数字、空格、问号、短横线）。写入路径与回填脚本都 import 它。
2. `mnemo/write_ops.py` 的 `_index_questions`：`aliases = [p for p in _declared_questions(...)
   if plausible_phrase(p)]`。
3. `scripts/backfill_alias.py` 删掉本地 `_BAD_CHARS/_ALLOW/_plausible`，改导入共享函数；
   末尾加全表 prune：扫描只覆盖 `state!='deleted'` 的记忆，已删除记忆名下残留的脏行不会被
   循环碰到，只能靠这一遍按尺子清掉（单测 `死记忆名下的脏行被全表 prune 清掉` 守着）。

线上动作（`docker cp` 三个文件 → `docker restart mnemo` → 容器内跑回填）：

```
docker exec -e PYTHONPATH=/app mnemo python /tmp/backfill_alias.py --apply
扫描 4770 条，有声明问法 153 条，共 793 个问法
已重建 153 条 alias
```

结果：`mem_alias` 817 → **810 行 / 158 mid / orphan 0 / 白名单外 0 行**。

端到端验收：`POST /v1/write` 写一条正文里故意夹两个切片的记忆，回查该 mid 只有一条
alias `alias 脏词过滤器怎么验收？`，两条切片都被丢掉；验收记忆随后置 `state='deleted'`
并清掉它自己的 alias（alias 回到 810）。

提交：`c3a9e2b`（尺子共享 + 写入过滤）、`46ca39e`（全表 prune）。

### 判官超时收到 4000ms（同日）

`bench_models.py --task judge` 连测三天情形：`agnes/agnes-3.0-flash` 稳定 0.7~0.8 秒。
`judge.timeout_ms` 从 8000 再收到 **4000**（仍是实测值的 5 倍余量）。改法同上，
`PUT /v1/policy/judge.timeout_ms?value=4000`，回读 `{"judge.model": "agnes/agnes-3.0-flash",
"judge.timeout_ms": 4000}`。worst case 从 8 秒压到 4 秒，正常写入 247ms 返回。

## alias 覆盖扩展：标题也当问法（0.6.72，2026-12-14）

前置体检：`active` 2627 条里 **772 条标题能过 `plausible_phrase`**，但只有 3 条在 `mem_alias`
里——alias 通道覆盖不到 3% 的活记忆，hard 档基本空转。

改法：写入路径 `write_ops._index_questions` 把标题（过同一把尺子、与声明问法去重）一起落表；
`scripts/backfill_alias.py` 的扫描 SQL 加 `title, state`，只给 `state='active'` 的标题建 alias
（归档条目进了也只会被 state 过滤掉，白占 hard 档）。

回填结果：`mem_alias` 811 → **1583 行 / 928 mid / orphan 0 / 白名单外 0 行**。

耗时核对：`alias.best()` 直接计时 1583 行是 **11.6~23.6ms**（五连均值 10.6ms），不是瓶颈；
`/v1/search` 二次复测 188~738ms，与改前同档（个别 700ms+ 是「怎么样」这类问句走其它分支）。

检索效果（标题当问句）：

| 问句 | 首位命中 |
|---|---|
| 路由器型号 | 斐讯 K2P 与沛喆 PZ-L8 两台（score 3，alias 精确） |
| 台式机配置是什么 | PC 硬件基线（2026-11-25 实测） |
| NAS 硬件规格 | 威联通 QNAP TS-453Bmini |
| 文风画像按样本提取 | 【提炼】按我贴在后面的样本提取文风画像 |

端到端验收：`POST /v1/write` 带 `title="机箱风扇转速"` 写一条，回查该 mid 的 alias 就是
`机箱风扇转速`；验收记忆随后置删并清 alias（行数回到 1583）。

## alias 通道抽测与自证（0.6.73，2026-12-14）

抽测方法：从白板 `short_talk` 里取 `role='user'`、4~22 字、带问号或疑问词的**真实用户问句**
149 条（去重后取前 80），逐条跑 `alias.best()`，命中的记忆用 `Embedder` 算余弦（问句 vs
标题+正文前 300 字），`max(cos) >= 0.45` 记作语义相关。

结果（cov 默认 0.75）：命中 **3/80**，语义相关 **1/3**；两条可疑是
`我的桌面上deskbox 是什么语言写的`（cos 0.37）和 `你叫什么名字`（cos 0.41）——都不算明显误伤。

覆盖率阈值试验：`cov` 0.75 / 0.65 / 0.55 三档命中数 3 / 4 / 4，可疑数都是 2。加一档没有换来
更多真命中，**不动这个旋钮**（样本太小，调它属于拿噪声当信号）。

所以这一版不加权、不降权，先给通道装计数器：

- `mnemo/search_chan.py` 加进程级 `_ALIAS_STATS`（`calls / hit / hard / soft / max_score`），
  带锁；`alias.on=0` 时整条通道不计数。
- `calls` 在 `return` 之前 +1——只统计命中的话"命中率"永远是 100%，看不见空转。
- `/health` 新增 `"alias_channel": {...}`，`api_health` 直接 import `alias_stats()`。

线上验收（重启后）：三次检索让 `calls` 2 → 5、`hit` 0 → 2、`hard` 0 → 2、`max_score` 3；
「今天成都天气怎么样」这种与库无关的问句不进计数里的 hit。

单测 `scripts/test_alias_stats.py` 5 条：一字不差算 hard / 整段包含记到分档 / 没命中 calls 涨
hit 不涨 / `alias.on=0` 不计数 / `alias_stats()` 返回副本且字段固定。

### 判官换模型后的回归：17/20 → 补一条规则 → 18/20（0.6.74，2026-12-14）

判官从已死的 `trae-cn/deepseek-v4.1-flash-max` 换到 `agnes/agnes-3.0-flash` 后，跑
`<repo>\判官回归\run.ps1`（20 组 × 每组 2 次投票）：

| 模型 | 准确率 | 必过掉的 | 中位延迟 |
|---|---|---|---|
| agnes/agnes-3.0-flash（改前） | 17/20 | #12 | 726ms |
| kiro/deepseek-3.2 | 17/20 | #12 #15 #19 | 1620~2428ms |
| agnes/agnes-3.0-flash（改后） | **18/20** | 无 | 804/810ms（两次） |

#12 是「体重 90→82kg、目标不变」，模型判 complement、理由"同一指标不同时点数据，合并保留进度"。
这个方向很危险：判合并 → 旧值不标被取代 → 两条矛盾信息一起活着、一起被检索命中。

改法：判官提示词 conflict 条补一句「同一属性的值前后不一样（体重 90→82、版本 0.6.7→0.6.9、
水位 30%→50%）也判 conflict，别因为"看着像进展"就判 complement」。
`判官回归\run.ps1` 的提示词必须与生产 `judge.py` 一字不差，已同步。

线上直调生产 `judge.llm_verdict` 四条验收：数值变更三条都 conflict（体重 / 版本 / 字数进度），
「NAS 装在机柜」对「NAS 管理地址」仍判 complement（位置+访问方式互补，没被误伤）。

### 写入去重分档计数（0.6.75，2026-12-14）

`/health` 新增 `dedupe` 段：`writes / exact / near / near_blocked / judge / below / edge`。
分档口径就是写入端原来的控制流，一条不少：

- 指纹相同 → `exact`（直接复用旧条）
- 余弦 ≥ `dedupe_near`(0.96) → `near`（合并进旧条）；被数值守卫或「同原话不同正文」守卫
  拦下的记 `near_blocked`（另存新条）
- 余弦落进 `[merge_zone_min_sim(0.62), 0.96)` → `judge`（灰区交判官，**跨 scope 同 kind**）
- 其余 → `below`；其中余弦 ≥0.45 的另记 `edge`

`edge` 是这次要盯的数：这批写入"像同一条但不够像"，现在无声无息进库，是重复条目慢慢长出来的
地方。等它跑出量，再决定 `merge_zone_min_sim` 要不要往下挪。

线上验收（重启后）：`POST /v1/write` 写一条「客厅落地灯的灯泡是 4000K 暖白」→
`dedupe` 变 `{writes:1, below:1, edge:1}`；再写一遍几乎一样的句子 → 返回**同一个 id**、
`reason=near-duplicate-merged`，`near` 变 1。验收记忆随后置删（`alias` 仍 1583 行，`active` 2630）。

## 灰区判的是谁：同 scope 单独记账（0.6.78）

`_similar_cross` 是按 kind 的**全局** top4，scope 早就是来源标签，所以同 scope 的 0.62~0.96 配对一直也在灰区判定里——别再按"同 scope 只过 0.96 那道闸"理解。

这一版不改阈值，只让计数说人话：

```text
dedupe.same_zone    同 scope 最近邻落在 0.62~0.96 的写入数
dedupe.same_judge   其中判官实际看到的就是这条同 scope 记忆的次数
dedupe.same_zone_samples  最近 5 条 (mid, cos)
```

日志里 `灰区判官候选：<mid> cos=… 同scope=…` 一行可直接复核。实测 90.5% 的同 scope 最近邻都在灰区、≥0.90 只 6.4%，所以不往 0.90 收紧：cross 那一路照旧 0.62，收紧只会把"同类不同事"从判官手里拿走。
## 判官回了什么：两格计数（0.6.79）

灰区每次付 0.7~0.8 秒给判官，却没人记它回什么。`/health` 的 `dedupe` 现在有两格：

```text
dedupe.judge_verdicts  duplicate / conflict / complement / unrelated / timeout
dedupe.judge_actions   resolved / split / merge / shadow / guarded / unrelated / …
```

`timeout` = 判官没答上来（超时/失败），单列，不和正常判决混。读法：complement 占比高说明 0.62 下界偏松；duplicate 占比高说明 0.96 那道闸漏得多；`guarded`/`shadow` 高说明调用没真正改变数据。