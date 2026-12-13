# Z.mnemo · 自托管长期记忆库

给 AI 助手一个**放在自己机器上、不会忘事**的记忆库。一套服务，多个程序共用（命令行助手、桌面工作台、手机端、MCP 客户端都行）。
**2 核 1GiB 的老 NAS 就能跑**：1 万条记忆、混合检索 p50 约 0.4 秒、稳态内存 180–230MiB。

> 名字来历：`mnemo` 取自希腊记忆女神 Mnemosyne（谟涅摩叙涅），词根 `mnem-` 就是"记忆"，
> 英语里的 mnemonic（助记口诀）、amnesia（失忆）同源。"Z" 是作者自己的前缀，`0.x` 表示接口还会变。
> Python 包名仍是 `mnemo`（不能带大写字母和点），`Z.mnemo` 是产品名与仓库名。
> **版本号只写一处**：`mnemo/version.py` 的 `VERSION`。README 标题不写版本（写着就一定会忘改），
> `mnemo.__version__`、FastAPI 文档的版本、`/health` 返回的 `version`、包元数据全部从它派生，
> git tag 用 `v<版本>`。数据库结构另有 `schema` 号（当前 21，由 `scripts/test_doc_schema_version.py` 盯着，写错会挂测试），在 `/health` 里和 `version` 一起给。

> 这不是"向量数据库 + 一个 SDK"的又一版。它解决的是长期跑起来才会暴露的那几个问题：
> 记忆越写越多之后怎么还找得到、旧事实被新事实顶掉怎么不打架、哪些话该忘、哪些话不许进库。

## 五分钟跑起来

**A. Windows 绿色包（不用装 Python，外行推荐走这条）**

1. 到 [Releases](https://github.com/masker-hash/mnemo/releases/latest) 下 `mnemo-win64-*.zip`（约 100MB）
2. 解压到你有写权限的目录（桌面 / D 盘都行；别放 `C:\Program Files`）
3. 双击 `启动.bat`：它会生成访问密码、自动挑没被占用的端口、**等服务真的通了再打开带密码的首页**
4. 浏览器没自动弹出，就把黑窗口里打印的那条 `http://127.0.0.1:7788/?token=...` 粘进浏览器

> 更细的步骤与常见问题见 [docs/quickstart.md](docs/quickstart.md)。

> 这一条到底验到哪一步，说清楚：包内的 Python 是嵌装运行时（`runtime\python.exe`），
> 已经在**只留 `C:\Windows\System32` 的受限会话**里验过（清空 `PYTHONHOME` / `PYTHONPATH` / `CONDA_PREFIX`，
> `where python` 找不到系统 Python）：导入 `onnxruntime / fastapi / uvicorn / tokenizers` 全过，
> 生成令牌、起服务、`/health` 报出版本、写入一条再检索回来，都对。
> 2026-12-13 又补验了**中文 + 空格路径**：解压在 `F:\临时 测试\mnemo 中文路径`，
> 48 秒解完 4155 个文件，12 秒内 `/health` 通、页面 200、写一条中文再搜回来命中——
> 数据库落在包内 `data\mnemo.db`，没往用户目录乱写。
> 2026-12-13 当天再补一项：**标准用户（无管理员权限）实测通过**——开 `mnemo_test` 账户，
> 四项现象全正常（无 UAC 要求、端口正常、浏览器自己打开、写一条能搜回来），
> 细节见 [docs/quickstart.md](docs/quickstart.md) 第 7.1 节。
> 2026-12-14 再补一项：**端口冲突场景实测通过**——7788 被别的程序占时自动换到 7790
> 并正常起服务；7788~7798 六个端口全被占时 30 秒内失败，控制台明确告知"六个端口全被占用"，
> 并生成 `诊断报告.txt`（含端口状况、占用进程、服务自己的报错原文，`token=` 已打码）。
> 顺带修掉一个隐患：以前 7788 上已经有一份在跑时，再双击会**在 7790 起第二个实例**、
> 两个进程抢同一个 `data\mnemo.db`；现在先探 `logs\port.txt` 记下的端口、再兜底探 7788，
> 已经在运行就直接打开页面并退出（换过端口的情况也认得出）。
> 这一轮还抓到一个更隐蔽的错判：老逻辑只找 `:7788 ` 这个字符串，
> 所以只要这台机器跟别的记忆库有一条 `TIME_WAIT` 连接（形如 `…:11979  …:7788  TIME_WAIT`），
> 就会误以为本地 7788 被占、白白跳到 7794。现在判据改成"这一行必须带 `LISTENING`"。
> 另外新增 `停止.bat`：双击即停，只停"`logs\port.txt` 记下的那个端口上、且映像名是 python.exe"
> 的进程（实测同一个端口被别的程序占着时会拒绝动手，不误杀）。
> 2026-12-14 当天还把包瘦了一轮并实测了两组时间：**包 70.7 MB**（从 96.9 降到 74.3 再到 70.7），
> `Expand-Archive` 解压 **19.8 秒**（2919 个文件，中文带空格路径），解压后**第一次双击到
> `/health` 通 7.4 秒**（无 `.env`、无 `data`，服务自己生成令牌和库；机器状态有波动，实测区间 7~9 秒）。
> 砍掉的是运行时用不到的东西：`jieba` 的 analyse/posseg/lac_small、`pip`/`setuptools`、`hf_xet`，
> 以及包里混着的 `mnemo\.git`（388 个文件的历史仓库，用户用不到，旧提交里还留着改造前的私有文案）。
> **还没验的只剩**：杀软（第三方，不止 Defender）拦截这一项极端情况。
> 碰到缺 DLL 或闪退，请开 issue 并把包里 `logs\server.log` 最后几行贴上。

**B. 源码（Windows / macOS / Linux）**

```powershell
git clone https://github.com/masker-hash/mnemo.git
cd mnemo

python -m venv .venv
.venv\Scripts\pip install -r requirements.txt        # macOS / Linux 用 .venv/bin/pip
.venv\Scripts\python scripts\gen_token.py --write    # 生成令牌，写进 .env
.venv\Scripts\python scripts\fetch_model.py --dest models --quantized yes   # 约 23MB
.venv\Scripts\python scripts\run_local.py
```

起完终端会直接印出带令牌的四个链接：`/` 是 3D 记忆星图，`/panel` 是管理面板，`/health` 是健康检查。

Docker、NAS（群晖 / QNAP）装法见 [`docs/deploy.md`](docs/deploy.md)；检索与写入的内部结构见 [`docs/architecture.md`](docs/architecture.md)。

## 长这样

| 进站首页：3D 记忆星图 | 管理面板：总览 |
| --- | --- |
| ![](docs/img/star.png) | ![](docs/img/panel.png) |
| 一颗星＝一条记忆，颜色＝类型，大小＝重要度，光晕＝被钉住；点一颗看全文，拖动旋转、滚轮缩放 | 条数、类型分布、向量后端、遗忘引擎状态；右上「✦ 回星图」带回首页 |

| 换模型：面板里点，不用改文件 | 自检完的选择：上传还是只存本地 |
| --- | --- |
| ![](docs/img/models.png) | ![](docs/img/feedback.png) |

<sub>四张图都是**演示库**（109 条虚构记忆，不含任何真实数据），所以条数比下文实测的 1.4 万小得多。</sub>

---

## 它能做什么

- **写入即记忆**：`POST /v1/memories` 存一条；有标签、来源、重要度、可见性三档（open / digest / sealed）。
- **混合检索**：一次查询同时走五路——向量（本地 ONNX 中文模型）、字面（SQLite FTS5 trigram）、包含关系、最近使用、重要度——用 RRF（倒数排名融合）合并，再按长度、标题覆盖、题型等做二次校正。
- **结构化事实层**：从记忆里抽出 `主体·属性=值`（比如"NAS·内存=10GB"）单独成表；检索时命中的事实会把它**出处那条记忆**顶到前面，问一句话就能拿到答案，不用读 300 字流水账。
- **口语查询改写**：主人问的是"存文件那台机器内存多大"，库里存的是"NAS"；这一层按"主语词 + 谓语词同时出现"的窄规则补规范词（可外置成 json，不用改代码）。
- **自动遗忘**：按半衰期衰减权重，分冷/归档/清除三级；owner 分区和重要条目免疫。
- **多客户端隔离**：同一个库，按 `x-mnemo-client` 认人；owner 档的记忆只对白名单端可见，陌生端只能拿到打码后的整理稿。
- **不联网也能用**：默认零外网请求。要更强的判定/摘要才需要接一个自己的模型网关（可选）。
- **自测**：自带冒烟脚本 `scripts/smoke_test.py`（五连全绿：存活、写入、按原话找回、读回、软删），面板里还有 12 项自检与一键反馈。**评测题库不放本仓**——那是一个独立项目（脱敏语料 + 金标 + 跑分明细），做好后以外挂方式接入，见 `docs/evaluation.md` 的契约。

## 30 秒起（Windows，什么都不用装）

给"不想碰命令行"的人。一个约 90MB 的压缩包，解压、双击，完事。

1. 拿到 `mnemo-win64-<日期>.zip`（发布页下载，或从作者索取）
2. **解压**到任意文件夹——不要在压缩包预览窗口里直接双击，那样跑不起来
3. 双击 `启动.bat`
4. 等 5 秒，浏览器会自己打开带令牌的页面

包里已经带好了 Python 运行时、运行依赖、中文向量模型。**不需要装 Python、不需要装 Docker、不需要联网。**

第一次运行可能被拦一下（未签名的本地程序），三个常见拦截的处理：

| 现象 | 怎么办 |
| --- | --- |
| 蓝色窗口"Windows 已保护你的电脑" | 点「更多信息」→「仍要运行」 |
| 杀毒软件报警/隔离 | 把这个文件夹加进信任区 |
| 浏览器"你的连接不是私密" | 点「高级」→「继续前往」 |

数据存在文件夹里的 `data/`，备份就是复制整个文件夹，换电脑拷过去还能接着用。
起不来会自己生成 `诊断报告.txt`，发给维护者就能定位；忘了密码就删掉 `.env` 再双击。

> 这个包由 `打包绿色版.ps1` 从主仓构建，内含版本号标记，可以核对是哪一次提交。

## 装在哪：PC 和 NAS 都行

同一套代码，四种装法，数据格式一致（记忆本体就是 `data/mnemo.db`，搬到另一台机器接着用）。详细步骤见 [`docs/deploy.md`](docs/deploy.md)。

| 目标 | 需要 | 起服务 |
| --- | --- | --- |
| **PC / 笔记本，什么都不想装** | 无 | 下载绿色包，双击 `启动.bat`（见上节） |
| **PC / 笔记本，愿意装 Python** | Python 3.10+ | `python scripts/run_local.py` |
| **PC，有 Docker Desktop** | Docker Desktop | `docker compose up -d` |
| **NAS（群晖 / QNAP）** | Container Station / DSM 的 Compose | `docker compose up -d` |

自己从源码起（而不是用绿色包）的好处是能改代码、能升级依赖；绿色包的好处是不用管环境。
两条路的数据库格式完全一样，`data/mnemo.db` 直接互搬。

Windows 实测（Python 3.13）：依赖全有现成轮子，不用编译；`vector_backend` 走 sqlite-vec，稳态内存 180MB 上下。
NAS 或 PC 上容器写不进 `data/` 时（绑定挂载属主是 root），在 `.env` 里加 `MNEMO_UID=0` 和 `MNEMO_GID=0`。

## 5 分钟起（Docker）

```bash
git clone https://github.com/masker-hash/mnemo.git mnemo && cd mnemo   # 私有仓库，会要你登录：账号 + 令牌当密码
cp .env.example .env          # 填一个 MNEMO_TOKEN（python scripts/gen_token.py 生成）
mkdir -p data models logs

# 可选：把向量模型放进 models/（不放也能跑，走 hash 兜底，质量差很多）
python scripts/fetch_model.py --dest models
python scripts/quantize_model.py --model-dir models     # 量化成 int8，24MB，省内存

docker compose up -d
curl http://127.0.0.1:7788/health
```

**没装 Docker 的机器**（Windows / macOS / Linux 都一样）：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
.venv/bin/python scripts/gen_token.py --write
.venv/bin/python scripts/fetch_model.py --dest models --quantized yes
.venv/bin/python scripts/run_local.py            # 默认 0.0.0.0:7788
```

**Windows 用户：双击 `启动.bat` 就行。** 它会自己找 Python、建虚拟环境、装依赖、生成令牌、起服务、开浏览器——
第一次跑要等两三分钟，之后每次几秒。下面那些命令是给它背后做的事，不用手动敲。

写一条、查一条：

```bash
TOKEN=$(grep MNEMO_TOKEN .env | cut -d= -f2)
curl -s -X POST http://127.0.0.1:7788/v1/memories \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"title":"NAS 内存","content":"NAS 是四盘位机型，内存 8G+2G=10G。","kind":"fact","scope":"owner"}'

curl -s -X POST http://127.0.0.1:7788/v1/search \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"query":"存文件那台机器内存多大","k":5}'
```

浏览器打开这几个地址（**首页和面板都要令牌**，`scripts/run_local.py` 启动时会直接把带令牌的链接印在终端里）：

| 地址 | 是什么 |
| --- | --- |
| `http://<机器>:7788/?token=<TOKEN>` | **进站首页**：3D 记忆星图，一颗星一条记忆，只读 |
| `http://<机器>:7788>/start` | 文字总览（条数、类型分布、向量后端、遗忘引擎状态） |
| `http://<机器>:7788>/panel?token=<TOKEN>` | 图形管理面板：记忆浏览、检索、写入、运营、自检与反馈、模型、维护 |
| `http://<机器>:7788>/help` | 中文接口说明书（每条接口可直接点"发送试试"） |
| `http://<机器>:7788>/docs` | 自动生成的 OpenAPI 调试台 |

## 模型

向量质量几乎全靠这个模型。三档，按机器选：

| 档 | 怎么来 | 体积 | 内存 | 说明 |
| --- | --- | --- | --- | --- |
| 不装 | 什么都不做 | 0 | 0 | 走 hash 兜底，能跑但"语义"很弱，只适合先跑通 |
| fp32 | `python scripts/fetch_model.py --dest models` | ~95MB | +100MB 左右 | 官方原始 ONNX，最准 |
| int8 | 再跑 `python scripts/quantize_model.py --model-dir models` | ~24MB | +40MB 左右 | 动态量化，1GiB 内存机器的推荐档 |

这三条命令用的包（`huggingface_hub`、`onnx`）已经写进 `requirements.txt`，`pip install -r requirements.txt` 一次装齐；
容器里则用 `docker compose exec mnemo python scripts/fetch_model.py --dest /models`（镜像里带 `scripts/`，NAS 上不需要宿主机装 Python）。

模型目录结构（脚本会按这个摆好）：

```
models/
├── config.json
├── tokenizer.json
└── model_quantized.onnx      # 没有这个文件时，也会自动找 model.onnx
```

模型加载失败不会让服务挂掉：会退到 hash 兜底并在 `/health` 里标 `degraded`。

### 换模型：面板里点，不用改文件

打开 `http://<你的地址>:7788/panel?view=model`，里头把两种"模型"分开了：

**语言模型**（分诊 / 判重 / 摘要 / 提炼用，不影响"能不能搜到"）。点一个预设就自动填好地址：

- 线下：Ollama、LM Studio、llama.cpp、局域网里另一台 vLLM —— 地址都是 `127.0.0.1` 或内网 IP，全程不出网。
- 线上：DeepSeek、通义千问、智谱、硅基流动、Kimi、OpenAI、OpenRouter —— 填自己的密钥即可。

三个按钮：`测试连接`（真发一次 `max_tokens=1` 的请求，回你毫秒数和失败原因的人话版）、`拉取模型清单`（从 `/v1/models` 里选，省得背模型名）、`保存并立即生效`（写 `data/llm.json` 并就地替换运行中的配置，**不用重启**）。还有一把 `关闭模型（不出网）` 的总闸，关掉后四个模块走本地规则回退，检索照常。

**向量模型**（决定"能不能搜到"）。面板会扫 `models/` 目录，列出每个模型的维度、体积、能不能用：

- 维度相同 → 只重编码；
- 维度不同 → 必须删掉 `vec0` 索引表重建，全库重编码（按钮上会标预计分钟数，按每条约 8ms 实测估）。

换完在后台跑，进度条实时显示，跑完自动刷新状态。

**线上向量模型（可选，默认关，会外发）**。面板最下面那块红框：填一个 OpenAI 兼容的 `/embeddings` 服务（硅基流动的 `BAAI/bge-m3`、OpenAI 的 `text-embedding-3-small`、自建 vLLM 都行），先点「试一条」拿维度和延迟（这一步只发一句固定的测试文本，不碰你的记忆），再勾选同意 + 手输「同意外发」才会开通。

开通后**每一条记忆的正文都会发给这个服务商**——这是本库唯一让内容离开这台机器的开关。标题、标签、作用域、来源不发。可以用，但要清楚代价：私人内容别用免费/公共额度；断网时检索退化成字面匹配（不崩，但变笨）。随时能切回本地，代价是全库重编码一次。

### 判官：判重、判冲突的那个模型（默认不开）

写入一条新记忆时，如果它和库里某条**已经很像**，服务要决定两者是什么关系——重复、补充、冲突、还是无关。做这个判断的模型调用叫**判官**。它不是每条都调：只有相似度过了阈值、规则判断不敢拍板的"灰区"才会问它。

**不开判官会怎样**（默认就是这个状态）：只走规则预检（字数差太多、标点/数字完全不同、正文一模一样），规则不敢定的灰区一律保守不动，记一条 `skipped` 到冲突表。结果是**记忆只增不改**——同一个人说了三遍"周三下午三点开会"，你会有三条，不会合成一条。

**开了之后**：重复的合并成一条（正文去重拼接）；冲突的进 `conflict` 表等裁决（`deferred` 状态，由定时任务或人工处理）；补充的按事实层并进原条。抽取链上还有**第二个判官**，判的是"这条候选还值不值得留"，由 `extract.utility_judge` 单独控制（默认 0 = 关，打开后每条候选多 1–3 次调用）。

**先看准不准，再让它动手**：`MNEMO_MERGE_SHADOW`（默认 `True`）是影子模式——判官照常判断、只记账不合并。跑几天翻 `conflict` 表看判定分布，确认误判少再关掉影子。

配置三档，优先级从高到低：

| 优先级 | 位置 | 怎么改 | 生效方式 |
| --- | --- | --- | --- |
| 1（最高） | `/data/llm_off` 文件 | 面板「关闭模型（不出网）」按钮，或手动建这个空文件 | 立即。文件存在即全部模型调用关闭，判官退回规则 |
| 2 | `/data/llm.json` | 面板三按钮（测试连接 / 拉模型清单 / 保存并立即生效） | 保存即生效，**不用重启** |
| 3 | 环境变量 `MNEMO_LLM_URL` / `MNEMO_LLM_KEY` / `MNEMO_LLM_MODEL` | 改 `.env` | 需 `docker compose up -d --force-recreate` |

判官失败（超时、断网、模型返回垃圾）**不会卡住写入**：保守当作"不敢判"，记 `deferred` 或 `judge_unknown` 后照常存进去。默认超时 2500ms 对本地小模型偏紧，跑 Ollama / LM Studio 建议把 `MNEMO_JUDGE_TIMEOUT_MS` 调到 8000–12000，否则会长期看到 `judge-timeout`。

## 多端接入：哪些现成、哪些没有

先说清楚**这个仓里只有记忆库**，不包含人格/情绪那一套。人格程序是另一个独立部署的东西，
它的内容可以写进一个专用的 scope 分区；本库不生成情绪、不做性格判定。

| 入口 | 状态 | 怎么用 |
| --- | --- | --- |
| **REST** | 现成，全量 60+ 个端点 | `/v1/search`、`/v1/memories`、`/v1/inject`（按当前话题注入几条记忆，塞提示词用）、`/v1/short/*`（短期白板）、`/v1/plan/*`、`/v1/profile`、`/v1/inbox`、`/v1/feedback`、`/v1/export` |
| **MCP over HTTP** | 现成，**只有 5 个工具** | `POST /mcp`（`memory_write` / `memory_recall` / `memory_search` / `memory_associate` / `memory_feedback`）。Claude Desktop、Cursor 这类客户端加一个 HTTP MCP 服务器即可 |
| **MCP stdio** | 现成 | `python -m mnemo.cli mcp`，给只能拉起本地进程的客户端用。注意它读的是**本机数据库文件**，不是远程服务 |
| **CLI（远程客户端）** | 现成 | `python -m mnemo.cli search "…" --remote http://nas:7788 --token <令牌>`；write / get / list / assoc / feedback / gc / export / import 都支持 `--remote` |
| **分端令牌（ACL）** | 现成 | `data/acl_tokens.json`：每个客户端一枚，锁 scope、锁读/写、可只给 `full` |
| **客户端识别** | 现成 | `x-mnemo-client` 头认人；owner 档只对 `MNEMO_CLIENT_ALLOWLIST` 里的端可见，陌生端只能拿打码整理稿 |
| **只读网关** | 现成（`MNEMO_READONLY=1`） | 同一个镜像再起一个容器，除 `search/inject/recall` 外全部写接口 403；公网只暴露这一个 |
| **调用留痕** | 现成 | `/who` 看谁在用、调了什么；敏感档越界有告警地址 |
| 各客户端的现成配置文件 | **现成** | 见 [`examples/`](examples/)：Claude Desktop / Cursor / Cherry Studio 的整份配置，改地址和令牌即可 |
| SDK（Python/JS/Go） | **没有** | 直接用 HTTP。SDK 会把版本维护变成负债，也会诱导人绕开 `/v1/inject` 的门槛逻辑 |
| OpenAI 兼容层 | **没有** | 本库不是聊天接口，不打算做。伪装成 `chat/completions` 会让"模型回答"和"库里捞出来的旧话"分不清 |
| SSE 服务端推送 | **没有**（`GET /mcp` 返回 405） | 客户端退回纯 POST 即可。真要推用 webhook（自建 webhook 即可），不用养长连接 |
| 移动端 App | **没有** | 手机浏览器直接用面板与星图，`copyCmd()` 已兜住局域网 http 下剪贴板不可用的坑 |

> **MCP 为什么只有 5 个工具？** 不是漏做。2026-12-07（T-303）主动从模型侧撤下 8 个：
> `short_*`（白板，人格程序走 HTTP）、`memory_get`（`memory_search` 的 `full=true` 已覆盖）、
> `memory_forget` / `gc` / `grow`（维护面交给定时任务，**不让模型随手删**）、`memory_list` / `stats`（只读巡检走 HTTP）。
> 依据是近 30 天 MCP 客户端调用量只有个位数，而注入（inject）才是主路。原因写在 `mnemo/mcp_server.py:137`，
> 别当成缺口又加回去。

**分端令牌怎么写**（`data/acl_tokens.json`，改完不用重启，按 mtime 自动重载）：

```json
{"tokens": [
  {"token": "给手机用的32位", "name": "phone", "scope": "default", "read": true, "write": false},
  {"token": "只读全库", "name": "readonly", "read": true, "full": false}
]}
```

`full: true` 等同主令牌（慎用）；带 `talker` 字段的令牌只能看绑定的那一份短期白板。

**Claude Desktop / Cursor 的 HTTP MCP 模板**：

```json
{"mcpServers": {"mnemo": {
  "url": "http://<你的机器>:7788/mcp",
  "headers": {"Authorization": "Bearer <MNEMO_TOKEN>"}
}}}
```



## 关键设计（以及为什么这么选）

1. **单文件 SQLite 是唯一真源**（`data/mnemo.db`）。没有第二个数据库、没有消息队列。理由：个人量级的记忆（万级）用不上分布式；单写者 + WAL 已经够，而"少一个组件"意味着备份就是复制一个文件。
2. **五路融合而不是一把向量**。实测纯向量在中文口语查询上会把"讲同一件事的长文"排在"一句话答案"前面；字面通道和事实层能把精确答案捞回来。
3. **事实层单独成表**，且事实的 `source_id` 必须指向**正文里真有这个值**的那条记忆——否则"置顶"会抬起一条没答案的长文（这个坑踩过两次）。
4. **可见性三档在服务端做**，不靠客户端自觉。
5. **写入侧就脱敏**：密码/token/私钥有标签或固定前缀的一律打码；另有一份可配置的字面清单兜住"没有标签的裸密码"。
6. **默认不联网**。模型、检索、遗忘全在本地；只有你显式配了 `MNEMO_LLM_URL` 才会调用外部模型。

## 性能（实测基线）

两台机器的数都列出来，别拿一台的延迟去推另一台：

| 指标 | 2 核 / 1GiB NAS（2026-11 测） | PC（2026-12 测） |
| --- | --- | --- |
| 库规模 | 9,700 条 active / 10,800 条向量 | 14,725 条 active / 236MB |
| 检索 p50 / p90 | 429ms / 570ms（int8、k=8） | **94–212ms**（服务自报 p50 181ms / p95 211ms，2026-12-12 复测） |
| 并发 | — | 20.8 QPS |
| 写入 | 10 条/秒（单客户端令牌桶上限） | 23.7 条/秒（同上限内实测） |
| 稳态内存 | 175–232MiB（评测时 ~600MiB） | 66MB 空载 / 180MB 常态 |

NAS 上那组数是 1GiB 内存、机械盘的保守值；PC 上是 SSD + 8 核。PC 那行的波动来自同时跑导出/无头浏览器时的负载——
同一条查询在空载时测过 94ms、在做 55MB 导出时测到 212ms，**别拿最好的一次当常态**。
想测自己机器，跑 `scripts/smoke_test.py` 或面板里的「自检反馈」。

## 安全与隐私

- 令牌鉴权是默认开的；`MNEMO_TOKEN` 留空时只允许本机 `127.0.0.1` 访问。
- 库里存的是你的原话，**别把 7788 直接暴露到公网**。要给外部用，走只读网关 + 反向代理 + 独立令牌。
- 敏感串清单、家人号码打码清单、告警地址、人格名都放在 `data/*.txt`（一行一个，`#` 注释），不在代码里，换机器不用改代码。

# 单测与 CI 的关系（先说清楚，别互相替）

`.github/workflows/ci.yml` 只有推上去才跑，所以"改 CI 的时候没人验"是这个仓的老毛病。
2026-12-14 之前它连单测都不跑（只 compileall + 起服务 + 冒烟），绿了也不代表单测过；
现在两档都在编译后加了「单测全跑」。想推之前先自己咬一次，跑这个：

```
pwsh -File scripts/ci_local.ps1 -Python .venv\Scripts\python.exe
```

它把 windows 那一档的五步原样搬下来（编译 → 单测 → 起服务 → 冒烟五连 → 造 4 条夹具断
`/v1/export?limit=2` 恰好 2 条记忆行），服务和数据都落在临时目录，不碰仓库里的 `data/`。
**它不是真 CI 的替代品**：装依赖那一步没有（用你现有 venv），ubuntu 档也模拟不了。

想验「别人 clone 下来到底装不装得上、跑不跑得起」，跑这个（约两分钟，会自己建 venv、走官方源装依赖）：

```
pwsh -File scripts/clone_check.ps1
```

它做的是：干净 clone → 新 venv（python 3.13）→ `pip install -r requirements.txt` → 34 个单测 →
本地 CI 五步。2026-12-14 实测整条链在干净目录里跑通，起服务后 `/health` 的 embed 是
`hash-ngram-512`——因为 clone 里没有 `models/`，这正是文档里说的「能跑但语义很弱」那一档，
要好检索必须按下面「模型」一节把模型拉下来。

## 目录

```
启动.bat          Windows 双击一键起（找 Python → 建 venv → 装依赖 → 生成令牌 → 起服务 → 开浏览器）
mnemo/            服务本体（REST + MCP + 调度器 + 检索/写入/遗忘/事实层）
scripts/          fetch_model.py / quantize_model.py / gen_token.py / smoke_test.py / run_local.py；`scripts/ops/` 是运维四件套（体检 / 拍快照 / 还原 / 冷层），怎么跑见 `docs/ops-tools.md`
examples/         Claude Desktop / Cursor / Cherry Studio 的现成配置，以及分端令牌模板
.github/workflows/ci.yml   CI：3.10 / 3.12 两档从零装依赖、起服务、跑冒烟五连
docs/             deploy.md（PC 与 NAS 怎么装、怎么备份迁移）、architecture.md（设计细节）、evaluation.md（评测契约）、forgetting.md（冷层与为什么不删）、ops-tools.md（运维脚本怎么用）、ops-policy.md（策略键全景）、naming-map.md（同名不同义的对照）
data/             运行时生成：mnemo.db + 配置小文件（不进 git）
models/           向量模型（不进 git）
logs/             日志（不进 git）
```

## 已知边界（说清楚，不吹）

- **没有重排器（reranker）**。1GiB 内存装不下一个像样的 cross-encoder，所以"两条都在讲同一件事、只是详略不同"的近义条，排序上仍会互相挤。这是当前质量的主要天花板。
- 中文优先。英文模型（minilm）能跑，但分词与改写层都是按中文口语设计的。
- **x86_64 优先**。`onnxruntime`、`sqlite-vec` 的现成轮子覆盖 Windows / Linux x86；ARM 机型（如群晖 DS120j 这类）装之前先确认 `pip install onnxruntime sqlite-vec` 能过，装不上会静默退到 hash + 全表扫描（能跑，慢且笨）。
- **评测题库不随本仓发布**。它是独立项目（脱敏语料 + 金标 + 跑分明细），做好后按 `docs/evaluation.md` 的契约外挂接入；本仓只保证"怎么量"的方法和接口，不附带具体分数。

## 许可

分三块，别混着看：

- **代码**：MIT。拿去改、拿去商用、拿去二次分发都行，保留 `LICENSE` 里的版权行即可。
- **文档**：CC BY 4.0。转载、翻译、节选都行，注明「来自 mnemo」并附仓库地址，改过就说是改过的。细则见 [`docs/LICENSE-CONTENT.md`](docs/LICENSE-CONTENT.md)。
- **名字、榜单、题库**：不在授权范围。「mnemo」这个名字与「官方」字样不随代码转让；README 里的评测分数是本项目在特定题库上的实测值，可以引用但要注明出处，不能当自己的效果；题库不随仓发布。

第三方代码只有 three.js 的两个文件（`three.min.js`、`OrbitControls.js`），MIT，版权行见 [`NOTICE`](NOTICE)。

有一处例外要说清：**`mnemo/star.html`（3D 星图首页）的页面主体来自一份作者无法确认的外部单文件，不在 MIT 授权范围内**，开源快照里由零依赖重写的 `mnemo/star2.html` 替代。证据与切换步骤见 [`docs/provenance.md`](docs/provenance.md) 第二节。

项目从哪来、借鉴了什么、和哪些同名项目做过比对，同样在 `docs/provenance.md`。

一句话版本：**代码随便用，文字署名用，名字换一个，分数别乱说。**












