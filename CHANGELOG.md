# 变更记录

只记"别人需要知道的变化"，不记内部重构细节。版本号与 git tag 对齐（`v0.0.1`）。

## 未发版 — 2026-12-11

### 新增：Windows 绿色免安装包

给"完全不想碰命令行"的用户。以前装它要过六道关：clone 私有仓库（要 GitHub 账号 + 令牌）、装 Python 并勾 PATH、pip 装 10 个包、看黑窗口报错、躲端口占用、猜从哪个地址进。前两道基本把非技术用户全挡住了。

现在一个约 90MB 的压缩包：解压 → 双击 `启动.bat` → 浏览器自己打开。包里带好了 Python 3.13.7 运行时、8 个运行依赖、中文向量模型（bge-small-zh-v1.5 int8），不装 Python、不装 Docker、不联网。

- 启动器自动做五件事：生成令牌、挑空闲端口（7788/7790/7792/7794/7796/7798 依次试）、起服务、轮询 `/health`、带令牌开浏览器
- 起不来时自动生成 `诊断报告.txt`（系统信息 + 端口占用 + 文件检查 + 日志尾），用户发给维护者就能定位
- 包内 `版本.txt` 记录代码提交、打包时间、依赖清单，可核对是哪一版

### 新增：`打包绿色版.ps1`

把上面那套手工流程固化成一条命令：`pwsh -File 打包绿色版.ps1`。runtime 有缓存，改完代码重打包约 30 秒。带冒烟（起服务 → 写一条 → 搜一条），冒烟不过不出包。

### 新增：CI 加 Windows 轮次

原来只有 ubuntu。用户绝大多数是 Windows，"ubuntu 能跑"说明不了问题。新 job 走 `scripts/run_local.py`（绿色包和双击启动器背后也是它），3.10 / 3.13 两档。

**顺带记录一个 Windows 专有坑**：`python -m mnemo.cli serve` 在 Windows 上取 `MNEMO_MODEL_DIR` 默认值会变成盘符根的 `\models`，模型永远加载不到、悄悄退化成 hash 兜底。`run_local.py` 把它解到脚本同级目录，所以是对的——这也是 CI 和启动器都走 run_local 的原因。

### 修复：英文 Windows 上起不来 / 冒烟失败（实为打印中文崩）

CI 的 windows 轮次首跑两档全红，看起来像"服务起不来"和"冒烟不过"，实际是同一个原因、两处表现：

- `run_local.py` 打印 `[mnemo] 地址 = ...` 时 `UnicodeEncodeError: 'charmap' codec can't encode characters`，进程直接退出
- `smoke_test.py` 打印带服务端返回体（含中文）的 `[OK] health ...` 时同样崩，退出码 1

英文 Windows 的控制台代码页是 cp1252，装不下中文；中文 Windows 是 936 所以本地怎么测都正常。两个脚本各加 `fix_console_encoding()`：把 stdout/stderr 重配成 UTF-8 + `errors="replace"`，一行日志编码不了打成 `?` 就过去，不许拖垮启动或测试。

> 为什么不做成公共模块：绿色包用的是 Windows embeddable Python，`runtime\python313._pth` 会开隔离模式，`python scripts/run_local.py` 时 `sys.path` 不含脚本目录，`import 同目录模块` 直接 `ModuleNotFoundError`——共享模块恰好在最需要它的场景失效，所以各内联 5 行。

### 修复：CI 的 windows 轮次"起服务成功但冒烟连接被拒"

GitHub Actions 在每个 step 收尾时会回收**该 step 起的全部子进程**。原来"起服务"和"冒烟"是两个 step，服务在切换时被杀，冒烟拿到的永远是 `ConnectionRefusedError [WinError 10061]`。合并成一个 step，并在末尾显式 `Stop-Process`。

顺带修掉校验里的一个假数：`Invoke-WebRequest` 的 `.Content` 是 `byte[]`，拿它数行数会把 1 条记忆数成 1280 行，改用 `curl.exe`（与 ubuntu 档一致）。

### 文档

- README 新增「30 秒起（Windows，什么都不用装）」一节，放在「装在哪」之前；附三个常见拦截（SmartScreen / 杀毒 / 浏览器警告）的处理办法
- 「装在哪」从三种装法扩到四种，标明绿色包与源码两条路的数据库完全互搬

### 修复（2026-12-11 上午已随 `f170d9b` 上线）

- **档案抽取超时**：`extract_facts` 超时 8 秒 → 25 秒。真实抽取 1.6~5.2 秒，日记类 10.2 秒，8 秒必失败且错误只打 warning。
- **接地闸**：抽取值里的数字串和 ≥2 位 ASCII 词必须逐个出现在原文里，纯中文措辞允许改写。影子数据 479 条复核：放行 473 / 拦 6 / 误杀 0。
- **抽取不再覆盖人工档案**：原来"旧行置信度 ≤ 0.75 才允许覆盖"，而全库有 39 条手工录的联系人档案置信度正好 0.70（地址、单位），切 on 后会被 0.75 的抽取值顶掉。改成 extract 一律不覆盖任何非 extract 行。
- **可观测性**：`/health` 增 `profile_extract`（9 个字段：ok/zero/fail/last_ok/last_fail/raw/kept/grounded_reject/dedup）和 `profile_rows`（只数当前有效行）。

## 未发版 — 2026-12-10 晚

### 修复

- **索引与删除不同步**：早期删除路径没走 `_drop_indexes`，全文索引和向量索引里积了 7123 条指向已删记忆的"幽灵行"（占索引 65%）。清完后 FTS 段从 28.4MB 降到 12.4MB，整库 240MB → 176MB，检索不再白扫三分之二。
- **`gc` 从此自愈**：FTS 清理口径从"没有对应记忆"收紧到"对应记忆不是活条目"，删完顺手 `optimize`；向量索引发现幽灵行自动 `vec_rebuild`。
- **面板两处口径错**：`vis.ok` 拿"名单全状态 210 条"比"只算 active 的 26 条"，差了 184 条墓碑，长期假报"漏标"；`next_due_at` 读 meta 的 `last_gc_at`，真值在 `oplog`，把 40 分钟前跑过的 GC 报成"逾期 22 小时"。现在口径统一按 `state='active'` 比对，清单里的过期 id 单列 `list_stale`。

### 新增

- `GET /v1/stats` 增加 `index_health`：`fts_rows / fts_ghost / vec_rows / vec_ghost / ok`。索引再出现幽灵行会自己报出来，不用再手工查库。
- 面板"记忆归档"块多一枚「清单过期 id」标签，说明 210 与 26 的差额是维护噪音、不是缺陷。

### 仓库结构

- 取消"主仓 + 发布仓"两层镜像：`repo` 直接对接 `github.com/masker-hash/mnemo`，远端 `main` 就是主仓 `HEAD`。两仓内容原本 78 个文件逐字节相同，这次只统一历史血缘（`96c79ba` 覆盖旧的镜像历史 `47bf9f3`）。发布用 `发布.ps1`。

## 0.0.1 — 2026-12-10（首个可发布版本）

### 能用的东西

- **写入即记忆**：`POST /v1/memories`；带标签、来源、重要度、可见性三档（open / digest / sealed）。
- **五路混合检索**：向量 + 字面（FTS5 trigram）+ 包含关系 + 最近使用 + 重要度，RRF 融合后做长度/标题/题型二次校正。
- **事实层**：抽出 `主体·属性=值` 单独成表，命中事实时把出处记忆顶到前面。
- **自动遗忘**：半衰期衰减，冷/归档/清除三级；owner 分区与重要条目免疫。
- **多客户端隔离**：按 `x-mnemo-client` 认人，owner 档只对白名单端可见。
- **三种入口**：`/` 3D 记忆星图（进站首页）、`/start` 文字总览、`/panel` 图形面板（记忆浏览/检索/写入/运营/自检与反馈/模型/维护）。
- **换模型不用改文件**：语言模型 11 个预设（线上 7 个 + 线下 4 个）、向量模型扫目录即换；异维度自动删表重建并在后台重编码。
- **线上向量模型（可选，默认关）**：三道门（试一条 → 勾选同意 → 手输「同意外发」），失败不抛异常、不写零向量。
- **自检与反馈**：12 项自检，每项写明目的与"不能证明什么"；跑完一个大按钮让你选"上传到 GitHub（开 issue）"或"只存本地"。

### 安装与部署

- `pip install -r requirements.txt` 一次装齐（新增 `huggingface_hub`、`onnx`，否则装模型那步会报 `No module named`）。
- `scripts/run_local.py` 起服务时直接印出带令牌的首页/面板/总览/健康检查四行链接。
- Docker 镜像带 `scripts/`，宿主机没有 Python 也能下模型：`docker compose exec mnemo python scripts/fetch_model.py --dest /models --quantize`。
- 镜像补装 `libgomp1`（onnxruntime CPU 后端依赖，缺了会静默退到 hash）。
- 新增 `pyproject.toml`：`pip install .` 与 `mnemo` 命令可用（之前只能从仓库根目录 `python -m` 跑）。

### 修复

- **只读网关从"文档里有、代码里没有"变成真有**：新增 `MNEMO_READONLY=1`，除 `search/inject/recall` 外所有写接口 403（实测 GET 列表 200、POST 搜索 200、POST 写入 403、POST /mcp 403）。
- 版本串统一：FastAPI `version` 与 MCP `SERVER_INFO.version` 原来都是 `1.0.0`，改为 `0.0.1`。
- **`/v1/export` 的 `limit` 一直没生效**：原来把整库拼进 `StringIO` 再一次性返回（14,725 条实测 55.23MB / 3.18s，1GiB 机器上内存会瞬顶）。改成逐行流式 + 真 `LIMIT`；前端读够就断，服务端跟着停。
- 面板删掉两套多余的画图页：S19 手写投影星图、静态「图谱」页；星图只保留进站那一套（照 NAS 版），面板顶栏加「✦ 回星图」并自动带令牌。
- 文档：`bench/` 已从本仓移出（评测属独立项目，按 `docs/evaluation.md` 契约外挂接入），README/deploy 中相关说法已改；`/` 现在是星图、`/start` 才是总览；版本号三处统一为 0.01 / `0.0.1` / `v0.0.1`。
- **`vis.ok` 假警报**（`mnemo/maint_ops.py`）：原来拿「名单全状态 210 条」比「标签只算 active 26 条」，域不一样必然差 184 条，全是墓碑。现在两侧都先收敛到 `state='active'` 再比缺口，名单里指向墓碑/归档的过期 id 单列 `list_stale`；面板加了一枚「清单过期 id」标签，免得 210 与 26 的差额看着像 bug。
- **`next_due_at` 假逾期**（同上）：原来读 meta 的 `last_gc_at`，真实记录在 `oplog`。改为取最新 `op='gc'` 的时间戳、meta 兜底，并加 `_parse_utc()` 容错（`Z` / `+00:00` / 小数秒 / 无时区）。

### 已知限制（不想让你踩坑）

- 没有重排器：近义长文仍会互相挤，这是当前质量天花板。
- 中文优先；英文可用但分词与改写层是按中文口语设计的。
- **x86_64 优先**：ARM 机型（如群晖 DS120j）先确认 `onnxruntime` / `sqlite-vec` 有轮子，否则会静默降级（能跑，慢且笨）。
- 不装向量模型时走 hash 兜底：能搜到刚写的话，但换个说法就找不到；面板会在总览顶部提示，不装也能继续用。
- 评测题库不随本仓发布。
