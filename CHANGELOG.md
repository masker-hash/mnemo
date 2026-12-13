# 变更记录

只记"别人需要知道的变化"，不记内部重构细节。版本号与 git tag 对齐（`v0.6.2`）。

## 版本号约定（2026-12-12 起）

- **唯一真源**是 `mnemo/version.py` 的 `VERSION`。`__version__`、FastAPI 版本、`/health` 的 `version`、包元数据都从它派生；git tag 用 `v` + 同一个号。不再有「三处必须一致」的手工同步（那次对不上就是这么来的：代码 1.0.0、README 0.01、tag v0.0.1）。
- `0.x` 表示接口还会变。次版本号标的是**能力阶段**，修订号留给修 bug；内部「第 N 层」是迭代序号，不当发布号。
- 数据库结构是另一条线：`db.SCHEMA_VERSION`（当前 20）只随迁移涨，不跟产品版本绑死。两个数都在 `/health` 里，核对线上跑的是哪一版时一起看。

## 0.6.55 — 2026-12-13（缺席判定：库敢说自己没有）

**为什么**：`/v1/search` 永远返回前 k 条，「库里没有」只能靠调用方自己猜；老档
`inject_reject_low` + `search.reject_sim=0.515` 量出来假题拦 9/14、真题误伤 4/82，
而且同一套阈值搬到一万五千条的真库上误标 37%——**绝对分不可迁移**，一条门槛顶不住。

**改了什么**

1. 新增 `mnemo/absent.py`：两段判定。段 1 用硬分直判两端（`top1 < 0.45` 缺席、
   `> 0.62` 在场，零模型调用）；灰区（0.45~0.62）交段 2，把 top3 的标题+260 字摘要给判官模型，
   只问「这三段能不能回答问题」，只收 `full/partial/absent`。`partial` **不拒答**只记软信号，
   超时/没配模型一律 `skip`（保守按在场走），并带 600 秒进程内缓存（键=问句+前三条 id）。
2. `inject._budget_fit` 挂上判定，`inject.render` 加缺席出口：判缺席就明说
   「【记忆库：没有相关记录】…不要拿别的片段硬凑」，而不是静默给空。
3. 七个键进 `policy_defaults.py`：`absent_mode`（0 关 / 1 影子 / 2 开，**默认 0**）、
   `absent.hard_sim`、`absent.gray_hi`、`absent.stage2`、`absent.model`、`absent.timeout_ms`、
   `absent.cache_ttl`。上线本身不改变行为；要开一个键，回滚也是一个键。
4. 新增 `scripts/test_absent_eval.py`（7 项：两端直判、零调用档、未配模型走 skip、
   缓存命中、partial 不算缺席）；新增 `tools/bench_absent_run.py`（逐题特征）、
   `tools/bench_absent_inject.py`（走 `inject.build` 的真口径）、`_pclab/tools/absent_lab.py`（离线网格）。

**实测（96 道 = 82 真题 + 14 假题，同一份 118 条夹具）**

| 做法 | 假题拒答 | 真题注入变空 |
| --- | --- | --- |
| 老档 0.515 门槛 | 9/14 | 4/82 |
| 新档只开段 1 | 6/14 | 0/82 |
| 新档段 1+2（`absent_mode=2`） | **13/14** | **3/82** |

段 2 单独看：判 `absent` → 13/14 与 4/82；判 `absent+partial` → 14/14 但真题误拒 22/82（所以 partial 不拒）。
片段加长到 700 字反而变差（真题误拒 4→6），故默认 260 字。端到端 96 道 149.8 秒，
61% 的题落灰区、单次复核 1.7~2.9 秒——延迟是这一版最大的代价，文档里写了怎么挪出同步链路。

**已知短板**：3 道真题被误拒（A01 内存多大、HO26 几台设备、P08 改代码留说明的讲究），
答案都在第二条或需跨条拼；假题 N06（青岛民宿叫什么名字）停在 partial 放过。
两个阈值只在夹具上量过，真库分布没量——所以默认关，先跑影子看假阳率再决定翻不翻。

**验收**：单测 26 个文件全过（新增 absent 7 项）；其余见上线记录。

## 0.6.54 — 2026-12-13（面板「归档」显示 0 修正；标准用户验证落文档；开关台账刷新）

**改了什么（四处，都是一句话级别的错，但都会让人看到假数字）**

1. **面板「归档」显示 0**：`panel.html` 取的是 `counts.archive`，而 `/v1/stats` 的字段叫 `archived`，
   字段名对不上不会报错，只会静默变成 0——线上实际 904 条，页面常年显示 0。
   同一处还有第二个错：记忆列表的状态下拉把选项值写成 `archive`，选「归档」查出来是空列表
   （实测 `?state=archive` 给 0 条、`?state=archived` 给 373 条）。两处都改成 `archived`。
2. **标准用户验证落文档**：`docs/quickstart.md` 新增 7.1 节，记录 2026-12-13 主人用 `mnemo_test`
   标准用户账户实测四项现象全正常（无 UAC 要求、端口正常、浏览器自己打开、写一条能搜回来）；
   `README.md` 把「还没验的是没管理员权限、杀软拦截、端口全被占」改成「只剩第三方杀软拦截与端口全被占」。
3. **开关台账刷新**：`docs/policy-switches.md` 按 2026-12-13 复测（线上 220 键）重写结论行——
   真死键 0、未登记 0、空转 3、关闭 15；并更正交接清单里两条错的：`distill.enabled` 现在是 1（开着）、
   `old_gen_w` 是 0.6（开着），不是"关着的开关"。**一个键都没删**，理由写进文档：
   15 个关闭键全有真读者，删掉只会回落到默认值或环境变量，行为不变、理由丢失，
   `retention_purge` 还可能在 `MNEMO_RETENTION_PURGE=1` 的环境里被悄悄打开变成真删。
4. 顺带：VACUUM 前的 199 MB 备份 `mnemo.db.bak-vacuum` 已删（删前跑过 `PRAGMA integrity_check` = ok，
   库 189 MB、15,629 条）。

**验收**：单测 25 个文件全过；判官回归见上线记录；题库 60/62、留出 43/58、注入 88/90 · 38/40、冒烟 11/11；
面板用 Edge 无头截图核对「活跃 / 冷却 / 归档」显示 2390 / 1114 / 904，状态下拉选「归档」能列出条目。



**问题**：判官回归里 `complement` 长期 0/5（duplicate 4/5、conflict 5/5、unrelated 5/5，总 14/20）。
根因不在模型，在提示词最后一句：「**如果两条各自单独看都已经是一条完整可用的记忆，就选 unrelated**……
宁可判 unrelated，也不要为了凑关系而选 complement」。这句把「同一对象的两个侧面」全推成无关，
互补合并这条路等于关死——该合的两条记忆永远合不起来，只会越堆越多。

**改法**：把「各自完整就无关」换成**主语口径**，判定分两步——
先判主语是不是同一个对象（同一款软件/同一项服务/同一个人的同一项指标/同一部作品/同一台设备）：
主语不同 → 只选 unrelated；主语相同 → 只在 duplicate / complement / conflict 里选。
主语相同时再分：同一事实不丢信息 = duplicate；数值时间结论矛盾 = conflict；各讲一个侧面、合成才完整 = complement。

**实验（先量后改，不拍脑袋）**：`_pclab\tools\judge_prompt_lab.py`，同一批 20 道金标、同一模型、每道判 3 次取多数，跑五版提示词：

| 版本 | 口径 | 总 | duplicate | complement | conflict | unrelated |
|---|---|---|---|---|---|---|
| p0 | 现役（宁可 unrelated） | 17/20 | 5/5 | **2/5** | 5/5 | 5/5 |
| p1 | 主语口径，无例子 | 19/20、20/20（两轮） | 4–5/5 | **5/5** | 5/5 | 5/5 |
| p2 | 主语口径 + 拿金标原句当例子 | 20/20 | 5/5 | 5/5 | 5/5 | 5/5 |
| p3 | 主语口径 + 换领域举例 | 18/20 | 3/5 | 5/5 | 5/5 | 5/5 |
| p4 | 主语口径 + 弱化"各自完整" | 19/20 | 4/5 | 5/5 | 5/5 | 5/5 |

p2 的 20/20 **不作数**——例子直接用了金标原句，是把答案背进提示词，换成真数据就不成立；
所以选 **p1**（不举例子，只改判据）。p3/p4 说明"加例子"反而把 duplicate 拉去 complement（#2 端口、#3 体重）。

**验收**：单测 25 个文件全过；判官回归（现役模型 ×2 取多数）**19/20**，complement 5/5、conflict 5/5、
unrelated 5/5，必过 13 道全在，中位延迟 1530ms；上线见巡检日志（题库/留出/注入/冒烟）。

**已知短板**：#2（「记忆库端口是 7788」vs「mnemo 跑在 NAS 的 7788 端口上」）仍在 duplicate/complement 之间翻，
属基线里标注的抖动题；影响是"该判重复的判成互补"，多拼一句不丢信息，不影响数据正确性。

## 0.6.53 — 2026-12-13（判官提示词改主语口径：complement 从 0/5 回到 5/5）

**问题**：判官回归里 `complement` 长期 0/5（duplicate 4/5、conflict 5/5、unrelated 5/5，总 14/20）。

**问题**：`start` 一个人 374 行，里面套着 `_last_op` / `_last_gc` / `loop` 三个闭包，`loop` 里的
13 个 try 块从"摄日记"一路排到"每日维护"。改任何一处都要在 374 行里翻；容器重启把循环
掐在半路那次（心跳一次都没落），就是这种结构的直接后果。

**结构**（脚本 `_pclab/tools/split_sched.py`，按行号切段、`--apply` 才写、自动 `.bak-sched-0.6.52`）
- `_last_op(store, op)` / `_last_gc(store)`：原闭包改模块级，显式传 store；
- `_tick_light(store)` 111 行：摄日记、放行待审池（inbox / extract）、分诊、清短流水、结重复；
- `_tick_audit(store)` 109 行：自验事实、WAL 截断、二元组倒排保鲜；
- `_tick_chunk(store)` 81 行：长文档补块、主题提炼、影子抽取日任务；
- `_tick_maintain(store, max_gap_h)` 55 行：每日维护判定 + gc + grow；
- `loop(store)` 19 行（只留节奏）、`start(store)` 7 行（只留开关）。

**拆分时踩的坑**：脚本从 `def` 行开始取体会把原签名和新签名拼成两个同名 def（报 `expected ':'`）；
函数头漏冒号同样报 `expected ':'`。改成从 `def` 下一行起切（329–333 / 336–348）即正。

**验收**：单测 25 全过；本地 7795 实测 45 秒内出现 `inbox_auto_promote_beat` 心跳、`gc/maintenance`
与 `grow/maintenance` 正常写入、0 Traceback；上线 59008e8，判官 15/20、题库 60/62、留出 43/58、
注入 88/90 · 38/40、冒烟 11/11。

**同版文档**（`docs/quickstart.md`）：第 3 步就地写两个坑（窗口一闪＝杀软拦 `runtime\python.exe`；
一直转＝端口被占）；新增第 4 节「第一次打开会看到这些名字，别慌」与第 7 节「开个标准用户试一遍」。

## 0.6.51 — 2026-12-13（面板「向量模型」卡片补说明）

**问题**：那一页只有维度 / 体积 / 状态三列数字，能看出体积差，看不出"该不该换"。

**改动**（`mnemo/panel.html`）：卡片顶部加一段带头说明——默认 `bge-small` 不是最强，是这台机器上
最划算（512 维、22.9 MB、单条约 8 ms、整页热态 300–500 ms，与 large 的召回差距在噪声区）；
表格每行模型名下加一行小字写各自优缺点；按名字模糊匹配，换目录名也不丢。

**验收**：上线 c3247f6，四把尺子正常；Edge 无头截图（`panel?token=…&view=model`）确认排版未挤压。

## 0.6.50 — 2026-12-13（清掉 `embedding_large` 第二向量通道：列、_large_sims、重排段一起删）

**起因**：`memory.embedding_large`（1024 维，569 条，2.2 MB）只在 `MNEMO_LARGE=1` 时才被读，
线上从没开过——"名字像主索引、实际零调用"。主人 12-13 拍板：清。

**做了什么（四处代码 + 线上两件事）**
- `db._init_large_col` 不再给 `memory` 加列（保留方法名与说明，避免后来人又当新主意捡回来）；
- `search_ops` 删掉"大模型重排"整段（本来靠 `self.large` 非 None 才跑，恒为 None）；
- `search_vec` 删 `_large_sims`；
- `store` 删 `LargeReranker` 装载；`search_row` 的取列白名单只剩 `embedding` 要剔；
- `policy_defaults` 撤掉 `large_pool` / `large_weight`（域索引 211 键/137 前缀 → 209/135）。
- 线上：`ALTER TABLE memory DROP COLUMN embedding_large`，并删同两键（policy 223 → 221 →
  220，其中 223→222 是 0.6.49 的 `state_seen.keep_days`）。

**验收**：单测 25 个文件全过（并修好 `test_policy_registered` 的域索引计数）；
上线后四把尺子与写读冒烟照旧。

## 0.6.49 — 2026-12-13（删掉 15.5 万行的 state_seen 死表，代码同步去掉引用）

> 说明：0.6.28 – 0.6.48 的逐版记录写在 `待办总表.md`（第 1–136 件），本文件当时没跟着更新，
> 之后按"每版回填一段"的节奏补。

**起因**：`state_seen`（已见去重缓存）自 2026-12-12 起没有任何写入点，15.5 万行、13 MB 只被清理逻辑空扫。
主人 12-13 给了"删"这句话。

**做了什么**
- 线上库先导出 CSV（`/data/_archive/state_seen-20261213.csv`），再 `DROP TABLE state_seen`。
- 代码侧四处收口：
  - `forgetting.prune_admin_logs` 清理清单去掉它（否则每轮 gc 都打一行 `no such table`，等于供着已删的东西）；
  - `scripts/ops/checkup.py` 的 `KEY_TABLES` / `RETENTION` / "只涨不跌"清单去掉它；
  - `policy_defaults` 撤掉 `state_seen.keep_days`，域索引从 212 键 / 138 前缀改为 211 / 137；
  - `db.py` 的名字对照注释从"三本审计"改成"两本"。
- 新单测 `scripts/test_prune_logs.py`：清单只剩两张、45 天前 oplog 被清且先导出、新库无此表照常跑完。

**没做**：线上 `policy` 表里 `state_seen.keep_days` 那行还留着（删键要单独点头），
`policy_audit` 会把它报成"真死键"，等统一清键时一并删。
`DROP` 只释放页，**库文件不会立刻变小**；要缩文件得停机跑 `VACUUM`，另说。

## 0.6.27 — 2026-12-13（检索一族 3410 行拆成 6 个 mixin，行为未改）

**为什么拆**：`search_ops.py` 是评估报告点名的"新巨石"——一个 `SearchMixin` 3319 行、
35 个方法。改一路通道的排序，要在一份三千行的文件里翻；新人（包括下一班的自己）
看不出接缝在哪。这跟 12-04 那次"十秒前的操作被当成别的会话"是同一类病：
不是记性差，是代码没让人一眼看清边界。

**怎么拆**（只搬不改）：

| 文件 | mixin | 方法 | 管什么 |
| --- | --- | --- | --- |
| `search_chan.py` | ChanMixin | 10 | 十一路通道各自的召回 + 图上扩散 |
| `search_score.py` | ScoreMixin | 2 | `_score_params`（口径）/ `_score_rows`（逐条算分） |
| `search_tail.py` | TailMixin | 5 | 尾段：降权阶梯、父条折叠、画像置顶、轨迹落库 |
| `search_recall.py` | RecallMixin | 3 | `recall` 一族 + `_where` |
| `search_vec.py` | VecMixin | 6 | 向量近邻、相似度材料 |
| `search_row.py` | RowMixin | 8 | 行级小工具（标题命中/原文回声/取行/匹配分） |

`search_ops.py` 从 3410 行降到 410 行，只留 `SearchCtx` 与 `search()` 主流程，
`class SearchMixin(ChanMixin, ScoreMixin, TailMixin, RecallMixin, VecMixin, RowMixin)`。
入口 `MemoryStore(ShortMixin, SearchMixin)` 完全不变，方法体一字未改。

**怎么保证没改坏**（三道）：

1. 拆分脚本按 AST 行号整段复制，保留原始缩进与注释；
2. 拆完逐方法比对源码文本：**35 个方法，不一致 0 个**（`verify_split.py`）；
3. `compileall` + 23 个单测全过 + 上线四把尺子（题库 60/62、留出 43/58、注入 89·38、冒烟 11/11）。

**别做的事**：`SearchCtx` 还留在 `search_ops.py`，`search_tail.py` 只在类型注解里用字符串引用它。
谁要把它挪进公共模块，得同时改 `search()` 的实例化点——这是下一刀，不是这一刀。

**第一次上线失败并已回滚（必须写明）**：

上面三道检查全过了，上线仍然 500：`/v1/search`、`/v1/inject` 报
`NameError: name 'SimpleNamespace' is not defined`（`search_score.py` 里 `_score_params` 用它）。
原因：`SimpleNamespace` 原本是 `search_ops.py` 文件头 `from types import SimpleNamespace` 进来的，
**不在 `storekit.__all__` 里**，所以 `from .storekit import *` 带不出来，拆文件时漏搬。
上线脚本当场判回归、自动回滚（`app-backup-20261213-0458.tgz`），线上未受影响。

教训与补丁：
- 逐方法比对只能保证"方法体没改"，**保证不了"方法用到的名字还在"**；
- 新增 `scripts/ops/check_undefined.py`（AST 收集裸名字，减去内建/局部/storekit `__all__`），
  上线前对改动文件跑一遍 —— 这次就是它先抓出来的（只有 `SimpleNamespace` 一个真缺，其余是对 `__all__` 的误报）；
- 拆完先在本机起服务跑一次 `write → search → inject`（`version=0.6.27`，命中 1 条），再上线。

## 0.6.26 — 2026-12-13（13 个"代码在读、却调不动"的策略键补进默认表）

**问题形态**：代码里 `policy.get("scene_open_w", 0.6)` 一直在读，但
`store._init_policy` 的默认表里没有这个键。于是两条后果同时成立：
打分**照旧用 fallback 在跑**，而 `PUT /v1/policy/scene_open_w` 回
`400 unknown policy key` —— "代码里有开关"这句话在接口上是假的。

**怎么找的**（不是 grep，是 ast）：

1. 扫 `mnemo/*.py` 里 `policy.get(...)` / `policy[...]` 的**字符串字面量**参数 → 真·直接读者；
2. 拉线上 `/v1/policy` 全量（210 键）求差集；
3. 差集里按"源码是否原样出现该串"再分：真死键 / 间接读者（走 `_days(key)` 这类变量传参）。

**结果**：真死键 **0 个**（12-12 的清零结论经 ast 复核成立）；间接读者 50 个都活着；
**未登记但代码在读 13 个**，全部补登，值一律等于代码里的 fallback，**行为零变化**。

补的 13 个（作用见 `docs/ops-policy.md` 一½节）：
`scene_open_w`、`like.title_weight`、`lowinfo_vector_w` / `lowinfo_like_w` / `lowinfo_fts_w` /
`lowinfo_cont_w`、`profile.prepend_min_conf_strong` / `profile.head_subject_gate` /
`profile.howto_demote` / `profile.direct_min_score_asked`、`dedupe.exact_always`、
`extract.promote_min_chars`、`grow_cluster_max`。

默认表键数 210 → **223**。守护测试 `scripts/test_policy_registered.py`（27 项：
键在表里 + 值对 + 源码真在读）。

**为什么值得单独一版**：这不是加功能，是把"名义上的开关"变成"真的开关"。
`scene_open_w` 这种直接乘分的键，以前只能靠改代码调——这正是排障时"改了没反应"的来源之一。

## 0.6.25 — 2026-12-13（体检一条命令；查清"日志清理没生效"其实是库龄不够）

- 新增 `scripts/ops/checkup.py`：**只读**，一条命令给出文件体积、前十张表/索引占用、
  关键表行数、状态分布、三张日志表按 policy 保留期的可删行数，以及"只涨不跌"判断
  （最后一行日期离今天几天）。
- 新增 `docs/ops-tools.md`：包内四件套（体检 / 拍快照 / 还原 / 冷层）怎么跑、输出怎么读、
  什么时候别跑。之前包里有脚本但没一句"怎么用"。
- **`docs/` 现在整目录进绿色包**（以前只拷 README / LICENSE / CHANGELOG）。否则上面那份说明
  解压后根本看不到。附带代价约 1 MB。
- **纠正一个误判**：0.6.24 修好 gc 后仍看到 `oplog` 85,284 行、`state_seen` 155,568 行没降，
  一开始以为是清理没跑。实测查下来：库龄只有 21 天（最早 2026-11-22），
  而保留期是 30/90 天，**三张表的可删行数都是 0**。清理逻辑没错，是时间还没到。
  这句话现在直接写在 checkup 的输出里，下次不用再推一遍。
- `state_seen` 自 2026-12-12 起无新行（代码里 0 个写入点），但它占的 13 MB（表 + 索引）
  要等 90 天窗口到期才收；提前清需人拍板，不自动做。
- 顺手修 CHANGELOG 版本号约定里 `SCHEMA_VERSION` 写的 19（实际 20）。

## 0.6.24 — 2026-12-13（gc 每次跑到最后一步就崩：忘了 import os）

**怎么发现的**：0.6.23 上线后想手动跑一轮 gc 验证 `keep_cold` 生效，调 `POST /v1/gc?apply=true`
直接 500。翻容器日志：

```
File "/app/mnemo/forgetting.py", line 624, in prune_admin_logs
    arch_dir = os.path.join(data_root(), "_archive")
NameError: name 'os' is not defined
```

`forgetting.py` 一直在用 `os.path.join`，但文件头只 import 了 `json / logging / math / time`，**没有 `import os`**。

**后果有多大**：gc 的顺序是「算分 → 改 state 并落库 → 刷 retention → **清理审计日志/轨迹/死边**」。
崩在最后一段，所以：
- 状态迁移**每次都生效**（所以冷层被捞回 active 时看得见）；
- 但审计日志、`recall_trace`、死边的清理**从来没真正跑过**——每一轮都在末尾抛异常收场。

这也是为什么 `oplog` 能长到 8 万多行、`state_seen` 15 万行没人收：负责收的那一步一直在崩。

**改法**：`import os`。一行。

**验证**：
- `scripts/test_keep_cold.py` 加了一条"gc 全程跑完不抛错"，5/5 通过；
- 前端 500 变 200：`POST /v1/gc?apply=true` 正常返回 `{cold, archived, recovered, purged}`；
- 线上跑完这一轮后 `active` 仍稳定在 2,141、`cold` 1,112（1,109 条人工冷层没被捞回）；
- 四把尺子：题库 60/77/81、假题硬答 14/14、留出 43/58、注入 89/90 与 38/40、冒烟 11/11。

**行为变化（明写）**：这一版之后，gc 末尾的清理会真正执行——审计日志/轨迹会开始按 policy 的保留期被裁剪，
这是"本来设计如此、一直没跑到"的那部分。第一次跑会有明显行数下降，属预期。

## 0.6.23 — 2026-12-13（`cold` 这个状态在线上根本存不住，修掉）

**怎么发现的**：0.6.22 那版刚把"冷层"做成运维命令，线上按 7 天阈值把 1,109 条转成 `cold`，
`active 3,249 → 2,140`，四把尺子全过。可三分钟后再看，`active` 又回到 3,250、`cold` 只剩 3。

**追下去**：`memory.updated_at` 显示那 1,109 条是在 19:05:08–19:05:11 被改回 `active` 的，
而那一秒正是 `forgetting` 的下一轮节拍。翻 `forgetting.py` 的 `imp_cap` 分支，第一句就是：

```python
if mode == "imp_cap":
    # cold/archived 存量回 active
    if st in ("cold", "archived") and not is_keep_archived(d):
        st = "active"
```

这是 2026-11-29 定的"遗忘=纯重要度+容量"：时间衰减不驱动迁移，于是历史上按分数降级的存量
每次 gc 都被无条件捞回来。它对**人工归档**已经开过一次例外（`meta.keep_archived`，12-01），
但**人工冷层**这个新用法没有对应例外。

结论：`cold` 在 `imp_cap` 模式下不是"冷却"，是"下一轮就复活"。人工冷层等于无效。

**改法**（照抄 `keep_archived` 的成功做法）：

- `forgetting.py` 新增 `is_keep_cold(row)`，认 `meta.keep_cold is True`；
- `imp_cap` 分支、`decay` 分支的"cold/archived → active"、以及"cold 因 retention 回升 → active"
  三处都加上这个豁免；
- `scripts/ops/freeze_cold.py` 转 cold 时**同时**把 `meta.keep_cold` 打上（原来只改 `state`）。

元数据解析失败一律按"没标记"处理——宁可让它照旧回 active，也不让一条真该回来的被永久卡在 cold 里。

**验证**：

- 新增 `scripts/test_keep_cold.py`，4 项全过：打了标记仍是 cold、没打标记照旧回 active、
  坏 meta 按没标记处理、`is_keep_cold` 只认布尔 `true`（`"yes"` 不算）；
- 单测 22/22；
- 线上重跑一次 freeze（N=7，1,109 条），**等过了两轮 gc 节拍再查**，`active` 稳定在 2,140；
- 四把尺子：题库 60/77/81、假题硬答 14/14、留出 43/58、注入 89/90 与 38/40、冒烟 11/11。

**行为变化（明写）**：只有带 `meta.keep_cold` 的条不再被 gc 捞回。没有任何一条现网数据带这个标记
（线上 `cold` 原本只有 3 条自动降级的），所以对存量零影响。

## 0.6.22 — 2026-12-13（把"忘"这件事做成一个可跑的命令）

这一版**不改检索行为**，加的是运维工具、文档和一处 README 更正。版本号往前走是为了让绿色包与文档对得上。

### 新增：冷层（`scripts/ops/`）

库会越长越大，但"删"这一步用户一直不肯给权限——删了不可恢复，而且"半年没被问过"不等于"没用"。
所以中间加一层可逆的 `cold`：`active`（参与召回）→`cold`（不参与，但仍可查）→`archived`→`deleted`。

- `freeze_cold.py`：判据是「活跃 + 从没被召回过 + 建于 N 天前 + **默认只碰外部资料**」。
  不加 `--apply` 只试算。
- `dump_state.py`：动手前导全表 `(id, state)` 快照。
- `restore_state.py`：按快照逐行还原，只改 `state`，不碰内容、不删行。

线上实测（2026-12-13，N=7 天）：候选 1,109 条（`doc` 432 / `insight` 410 / `doc_chunk` 267），
转后 `active 3,249 → 2,140`。题库 `60/77/81`、假题硬答 `14/14`、留出 `43/58` **全部不变**；
注入那两组第一次跑出 85/36，同侧补跑一次回到 89/38 —— 是这套尺子的已知抖动，不是冷层造成的。

### 新增文档 `docs/forgetting.md`

写清三条：为什么不做自动删除、判据四条、以及**为什么不接定时任务**（一接上就变成没人看的隐形默认值，
新装库第一次跑就可能把用户的资料批量冷掉）。附带回滚命令。

### README 更正

原文写着"从没装过 Python 的裸机双击还没验"。现在补上了能补的部分：在只留 `C:\Windows\System32`
的受限会话里（清空 `PYTHONHOME` / `PYTHONPATH` / `CONDA_PREFIX`）——`where python` 找不到系统 Python，
包内运行时导入 `onnxruntime/fastapi/uvicorn/tokenizers` 全过，生成令牌、起服务、`/health` 报版本、
写入并检索回来全对。**风险已从"依赖缺失"降为"环境差异"**（没管理员权限、杀软拦、中文路径、端口全占）。

### 关于 0.6.16 没单独发 Release

那一版只改注释与 `docs/naming-map.md`，当时判为不必重打包，其内容已随 0.6.17 的包一起发出。
不再单独补发——补发等于造一个"当时的包"，而代码早往前走了。

## 0.6.21 — 2026-12-13（标题稀词通道：打开就 500 的 bug 修掉）

**发现过程**：查 `docs/policy-switches.md` 里标"未量"的 `title_rare_boost`，按规矩直接写夹具库 policy 设成
1.0 再跑题 —— 不是分数变化，而是**整个跑分崩掉、结果文件都没生成**。进容器复现得到：

```
File "/app/mnemo/search_ops.py", line 278, in search
    _ids_title = self._chan_title_rare(q, where, params, scope, scopes, policy, _like_terms)
NameError: name '_like_terms' is not defined
```

**根因**：`_like_terms` 是在同一个 `search()` 里、**后面 like 通道那一段**才被算出来的局部变量（约 L558），
而稀词通道的判断在这之前（L276）。所以只要 `title_rare_boost > 0`，检索必 500。

线上这键一直是 0（默认也 0），两年没人打开，于是这条通道**从上线起就没真正跑通过**。
代码里 `_chan_title_rare` 的注释还写着"实测近 24 小时这条通道报警 8 次，一次也没真正生效过"——
T-292 修的是它内部 `_w` 的坑，漏了外层这个 NameError。

**改法**：调用时传 `None`。函数本来就支持这条路 —— 它内部是
`for _t in (like_terms or segment_terms(q, minlen=2, stop=LIKE_STOP))`，传空会自己切词。

**验证**：`verify_title_rare.py` PASS —— 造一条标题含稀词「千问」正文不提的记忆 + 一条长规矩条，
`title_rare_boost=0` 与 `1.0` 两次请求都返回 200（修前 1.0 必 500），且稀词条进前三。
单测 21/21；四组比对以 0.6.20 为基线一致（search 934 / mem 629 / client 266 / health 147；
mem 侧第一次出现已知的 507 抖动形态，同侧第二次与旧侧都是 629）。

**行为变化（明写）**：默认值**没有改**，仍为 0。这一版只是让这个开关"打开时不崩"，
开不开、开了分数如何，用夹具量完再定（量完写进 docs/policy-switches.md）。

## 0.6.20 — 2026-12-13（更正 0.6.19 的测量误判）

**这条是给上一版纠错，不是新功能。**

0.6.19 写着"`chunk_recall_weight=0.3` 掉 3 题（60/82 → 57/82）"，并据此把默认值改回 0.0。
复核发现**那 3 题是测量工具造成的，不是开关造成的**：

- 用 `跑题.ps1 -PolicyJson` 传一个**无害**参数 `{"channel_limit":100}`（线上本来就是 100），
  分数同样变成 `@1 57/82` —— 说明只要走这个 patch 流程，成绩就会变；
- 改成**直接写夹具库 policy 表**再跑（绕开 patch）：`0.0 → 60/82`、`0.3 → 60/82`，**一模一样**。

所以：`chunk_recall_weight=0.0` 这个值保留（与线上一致、少一条通道少一份延迟），
但"掉 3 题"这个理由撤回。`docs/policy-switches.md` 第 4 条新增规矩：
**任何"改一个参数看看分"的实验，先跑一次无害参数作对照组；对照组也变，这工具就不能用。**

**查到了确切原因**（补记）：`跑题.ps1 -PolicyJson` **不是**"改 policy 的某个键"，它整块替换
`channel_weights`（脚本里固定调 `patch_policy.py <db> channel_weights <json>`）。传
`{"chunk_recall_weight":0.3}` 等于把通道权重表换成只有这一个键 —— `vector / fts / like` 的权重全没了，
成绩自然掉。现在该参数只接受通道名，传别的一律报错拒跑，并提示改用 `tools/fix_pol.py`。

验证：单测 21/21；四组比对以 0.6.19 为基线全部一致（search 934 / mem 629 / client 266 / health 147）。
纯注释与文档改动，不改变任何运行时行为。

## 0.6.19 — 2026-12-13（长文档通道默认改回关闭 + 开关台账）

**这版修的是 0.6.15 留下的一个错误判断**。补默认 policy 表时，`chunk_recall_weight` 被从线上的 0
改成了 0.3，理由是"新装库让长文档能召回"——**没有量就下了结论**。

现在量了。同一份夹具（118 条语料、82 道真题、指纹 `6d0223bcbb976c93`）：

| `chunk_recall_weight` | @1 | @3 | @5 |
| --- | --- | --- | --- |
| 0（线上真实值） | **60/82 = 73.2%** | 77 | 81 |
| 0.3（0.6.15 写进默认表的值） | 57/82 = 69.5% | 74 | 79 |

开这条通道**掉 3 题**。它不是调优旋钮，是负收益通道，默认就该关。默认表改回 `0.0`，注释里带上
> **注（0.6.20 更正）**：上面"掉 3 题"判断有误 —— 那 3 题来自 `跑题.ps1 -PolicyJson` 的 patch 副作用，
> 不是这条通道的效果。直接写夹具库 policy 复核，0 与 0.3 都是 `@1 60/82`。值仍保留 `0.0`，理由改为
> "与线上一致、少开一条通道"。
这组数和夹具指纹。老库不受影响（`_init_policy()` 只在键不存在时写入）；验证：新装库 210 键、
`chunk_recall_weight=0.0`，老库手改成 0.3 后重开仍是 0.3。

**顺带补了一份 `docs/policy-switches.md`**：把 210 个键里值为 0/false/off/空的 17 个逐个定性。
核完的结论和评估报告不同——不是"13 个长期关着的开关"，而是**8 个根本没接线**（`debug.timing`、
`channels.skip`、`like.anchor_weight`、`extract.utility_judge`、`extract.window_turns`、
`extract.semantic_dedupe`、`inject.owner_boost`、`inject.snip_lines`，代码里搜不到读取点）、
**9 个是活的但有意关着**。前者让人以为"关着某个功能"，其实功能不存在；后者每个都写了"关着损失什么、
开着要付什么"，没量过的标"未量，动前先量"。

验证：`verify_chunk_weight_default.py` PASS；单测 21/21；四组比对以 0.6.18 为基线全部一致
（search 934 / mem 629 / client 266 / health 147）——比对库里没有长文档分片，通道空转，所以响应无差异。

## 0.6.18 — 2026-12-13（抽取队列接上自动放行）

**病灶**：`extract_candidate` 和待审池是同一类断头路。`promote_pending` 只被命令行与
HTTP 路由调用，**调度器从来不调** —— 12-12 实测 129 条 `pending`、24 小时晋升 0 条，
最老的一条从 12-11 06:24 一直等到 14 天过期。判官早就给了"该入库"，卡在没人去搬。

**改了什么**：`scheduler._extract_promote`，挂在同一个 30 分钟节拍上，位置在待审池放行之后、
分诊之前（都是查表 + 至多 5 次写入的轻活，先做，免得被后面的模型调用拖成半路）。

- 每轮最多 5 条、每天最多 60 条，计数累加在 `oplog` 的 `extract_auto_promote` 上；
- 放行范围只认 `policy.extract.promote_kinds`（生产是 `rule,decision`）。`fact / event /
  preference` 不在这里放，交给 `extract.pending_ttl_days`（14 天）到点标 `expired` ——
  行和 `quote` 都留着能复盘，只是不再占 `pending`、不再成天挂在队列里；
- 写库走 `promote_pending` 自己的批次去重（`batch_dedupe`）：换词重复的候选标 `dup_skipped`，
  不写，自动跑不会刷出副本；
- 心跳写 `extract_auto_promote_beat`（`promoted / merged / dup_skipped / candidate / note`），
  队列到底在动还是没动，看 oplog 就知道。

**行为变化（明写）**：`rule` 与 `decision` 会开始以每 30 分钟最多 5 条的速度自动进长期库。
验证：`verify_extract_promote.py` 五情形 PASS —— rule/decision 各落一条、`fact/event/preference`
原样留在 pending、第二轮跑出 `promoted: 0`（幂等）；单测 21/21；四组比对以 0.6.17 为基线全部一致
（search 934 / mem 629 / client 266 / health 147）。

## 0.6.17 — 2026-12-13（待审池自动晋升：修误判，并让"0 条"可解释）

**病灶（实测，不是推测）**：线上 `inbox_auto_promote_beat` 长期是
`{"promoted": 0, "candidate": 12}` —— 每轮筛出十来条候选、一条都没放行。抽检 20 条候选逐条
过判定函数，发现两类**明确的误伤**：

1. `_ASK_RE` 里单独一个 `还是`：`可以 跑的时候还是让用户自己选择分档跑` 是**决定**，
   被两个字判成问句挡掉；`是否` 同类——`校验备份是否真能用` 是**规则**，也挡；
2. `_auto_promote` 还调了 `store._looks_like_question`，那个函数把 `是否 / 什么 / 谁 / 多少`
   都算疑问词（它的口径是"宁可漏拦"，用在别的场景合理），叠在这里把规则句也一起拦了。

**改了什么**：
- `_ASK_RE` 去掉 `还是`、`那个好/这个好`，补 `吗$ / 呢$`（句末语气词），其余强疑问词保留；
- `_auto_promote` **不再**调 `store._looks_like_question`，只认 `_ASK_RE`；
- 每条被挡的原因现在计数进 `filtered`（`short / question / proc / cred`），写进 beat 的 oplog——
  下次 `promoted: 0` 时能直接看到是哪道闸挡的，不用再抽检。

**行为变化（明写）**：会有更多待审条目自动进长期库。兜底不变：长度 ≥15 字、日上限 15 条、
凭据两道闸、流程描述闸。上线后线上 30 条 `pending`（含"评测器页面挪到横评页""这些实测只能以
用户实际情况作答"这类真实决定）会按每轮 3 条慢慢放行。

**验证**：
- 专项脚本 `verify_auto_promote.py`：6 种情形 PASS —— 放行 2（规则句、含"还是"的决定），
  挡住 4（真问句 `怎么`、短句、流程描述、凭据），`filtered = {short:1, question:1, proc:1, cred:1}`；
- 单测 21/21；
- 四组同请求以 **0.6.16（4e7dab8）** 为基线：search 934 / mem 629 / client 266 / health 147
  **全部逐字节一致**（本刀不碰检索路径）。

---
## 0.6.16 — 2026-12-13（三本"审计"口径更正，不改行为）

**查出了什么**：`docs/naming-map.md` 原来把 `oplog` / `state_audit` / `state_seen` 三张表
并列成"三本审计、都在记"。逐个核查后发现三种完全不同的状态：

- `oplog`：代码写，**活**（84,807 行）；
- `state_audit`：代码里 `grep` 不到任何 INSERT，但**一直在写**——写入点是挂在 `memory` 上的
  SQL 触发器 `trg_state_au_upd`（`AFTER UPDATE OF state`）和 `trg_state_au_del`（`AFTER DELETE`）。
  最后一条 `2026-12-13T00:36` 正是 0.6.15 上线那次状态变更写的（42,462 行）。
  **教训**：光 grep 代码会把它误判成死表；
- `state_seen`：代码里没有任何写入点，实测「今天 0 行、发一次检索也不增加」，**是死表**。
  15.5 万行全是 11-27 到 12-12 的历史遗留，现在只有 `forgetting.py` 的清理逻辑每天扫它一遍。

**改了什么**：只改注释与文档，零行为变化。
`db.py` 建表处注释标出三种状态与触发器来源；`forgetting.py` 的清理说明补上"state_seen 无写入点，
清理只为收历史残留"；`naming-map.md` 第 3 节加"谁在写/状态"两列 + 一段核查结论。

**没做**：`state_seen` 那张 15.5 万行的表**没有删**。它是纯日志、删了不影响记忆，
但删表是数据变更，等一句话再说；现在的清理会在 90 天窗口里慢慢收。

**验证**：编译过、单测 21/21；四组同请求只差 `version` 字面（无行为差异）；上线四把尺子照旧。

---
## 0.6.15 — 2026-12-13（默认 policy 表补齐 63 个漏登记键）

**发现**：拿线上 210 个 policy 键和代码里的 `defaults` 表逐个核对，**63 个键代码里一直在用、
默认表里从来没有**。后果是两件具体的事：

1. 新装出来的库缺这 63 个键 → `PUT /v1/policy/<key>` 返回 400「键未定义」，只能手改数据库
   （0.6.9 的 `like.index.*` 是同一类事故，当时只补了 5 个）；
2. 这些键在新库里只能落到代码的兜底默认，而线上是当年直接改库留下的调优值 ——
   **新装库和线上行为不一致**，这恰好是「给外行用」最怕的那类差异。

**改了什么**：63 个键按线上现值补进 `store.py` 的 `defaults`。三处例外（不能用线上值）：
- `judge.model` → 空串：开源不带内部的 `trae-cn/...` 端点，判官本来就默认不开；
- `chunk_recall_weight` → 0.3：线上 0 是调优结果，新装库留 0.3 才能召回长文档；
- `channel_gate` → `off`：与本轮裁决一致，保持关闭。

**不会覆盖老库**：`_init_policy()` 只在 `if k not in existing` 时写入，已有值一律不动。
验证里专门把老库的 `channel_limit` 手工改成 77，新包打开后仍是 77。

**验证**：
- 编译过、单测 21/21；
- 全新库 policy 键数 **157 → 210**（与线上同数）；老库打开后仍是 210，手改值保住；
- 四组同请求：`search` 854 → 934 行，差异全是「同一个查询，旧包全新库返回 0 条
  （`reason: 过了门但没有够像的记忆`），新包返回 2 条相关记忆」——这是要修的目标效果，
  不是回归；mem 只差 `write_empty`（0.6.13）、client/health 只差 `version`。
- 线上不受影响：210 个键都已存在，一个值都不会被改。

**补做（同库快照对照，2026-12-13 00:50）**：上面的差异在"各自新建空库"上没法判断好坏，
于是固定一份 30 条数据、旧包建库、复制两份，分别用旧包与新包跑同一组 30 道问答：

| | @1 | @3 | @5 |
|---|---|---|---|
| 旧包（缺 63 键） | 16 | 17 | 18 |
| 新包（补齐） | **24** | **29** | **30** |

题数 30，目标就是问句对应的那一条。**@1 16 → 24、@5 18 → 30**：旧包在新库上检索
严重退化（缺默认键只能落兜底默认），补齐后恢复正常。这是本版最硬的一块证据。
脚本 `_pclab\tools\same_db_cmp.py`（`build`/`old`/`new`/`report` 四步，可重跑）。

---
## 0.6.14 — 2026-12-13（热索引改名 vec_memory -> vec_index）

**改了什么**：sqlite-vec 的热索引表从 `vec_memory` 改名 `vec_index`。带一整套 shadow 表
（`vec_index_chunks` / `_info` / `_rowids` / `_vector_chunks00`）一起换。

**为什么**：原名里带 `memory`，看起来像"记忆本体"，实际只是"记忆上的一层索引"——
真源是 `memory.embedding`，删了它数据一点不少。这正是评估报告第 ③ 条"同名不同义"里最误导人的一对。

**老库怎么升**：`_init_vector()` 里先跑 `_migrate_vec_table()`：
- 没有 `vec_memory` → 什么都不做；
- 两个名字都在（上次迁移中断）→ 删旧名，不留两本账；
- 只有旧名 → 按旧表定义里的维度建 `vec_index`，**逐行搬**旧表数据，删旧名，记一条 oplog。

不用 `RENAME`：vec0 是虚表，改名要跟着改一串 shadow 表，逐行重建更稳。
迁移失败不阻断启动：异常吞掉 + warning，旧名继续可用，下次启动再试。

**验证**：
- 编译过、单测 21/21；
- `verify_vec_migrate.py`：旧包建 40 条的库 → 新包打开后只余 `vec_index` 与它自己的 shadow 表，
  行数 40/40，6 条查询的 5 个近邻**逐条相同**；再打开一次幂等；
- 四组同请求：search **854 行逐字节一致**；client/health 只差 `version` 字段（版本号自然变化）；
  mem 只差 `write_empty`（0.6.13 的目标改动）。

**踩的坑（记下来）**：首版用 `INSERT INTO vec_index ... SELECT ... FROM memory` +
`WHERE length(embedding)=?` 回填，行数是 0；并且批量改名替换时把迁移里那句
`DROP TABLE IF EXISTS vec_memory` 也替换成了 `vec_index`，等于**自己删掉刚建的新表**。
后来改成逐行 insert、改回删旧名，才跑通。

---
## 0.6.13 — 2026-12-13（空正文不再报 500）

**改了什么**：`POST /v1/memories` 与 `/v1/memories/batch` 在进 store 之前检查正文：
空串或纯空白 → **422** +「content 不能为空：一条记忆至少要有正文（纯空白也算空）。只想记标题，就把标题也写进 content。」

**为什么**：原来空正文会一路走到 `store.remember` 里抛异常，HTTP 层兜成 **500**。500 的语义是
"服务端出错"，可这明明是调用方写错了——错误码给错，调用方（尤其模型自己）会当成服务故障去重试，
问题被掩盖。批量里则只把这一条记成 `422: ...`，其余照常写（与「时间写法不对」的处理一致）。

**验证**：
- `compileall` 过、单测 **21/21**；
- 专项脚本 `verify_empty_content.py`：空串 422、纯空白 422、正常 200、批量 3 条里第 2 条 `422: ...`
  其余 ok、最终库里 3 条（正常 1 + 批量 2）；
- 四组同请求：search 854 / client 266 / health 147 逐字节一致；mem 只有 `write_empty` 一处不同，
  正是 500→422 这个目标改动（+2 行 detail 文本），其余 628 行相同。

**没做的**：`/v1/memories` 的其他入参校验（超长标题、非法 scope）不在这一刀。

---
## 0.6.12 — 2026-12-13（评分主循环搬出 search()）

**改了什么**：`search()` 里 360 行评分循环（`for row in rows:` 到 `results.append(item)`）原样搬进
`_score_rows(rows, fused, sim_of, chan_trace, expanded_ids, q, policy, explain, _sp) -> list[dict]`，
调用点三行。**判分规则一行未改**。**`search()`：666 → 306 行**（从 1,258 起累计 **-952，减 76%**）。

方法体里叠着二十多道「折价 / 加成」（auto-capture / exp-log / stale / 覆盖率 / 标题 / 日期 / 问值 /
碎片条 / 定义型 / 恢复意图 / 元认知 / 原话条 / 整句抄问句 / 导入长文 / 评测台 / 专有名词 / 长文长度 /
极短不沾题 / 仅字面命中 / 闲置 / cold 等），每道都带着「治哪道题、实测亏多少、为什么默认关」的注释；
现在它们自成一节，输入全部来自 `_sp`，改一条规则时能直接看到它读哪些输入、乘在哪一步。

**一处事故（真炸过，记下来）**：第一版把方法参数命名为 `sp`，而方法体里（从上一刀起）读的是 `_sp.xxx`
——`search_cmp` 的记录从 854 行掉到 172 行，说明检索整条 500 了。改名 `_sp` 后 854/854 逐字节一致。
教训：搬方法时，**参数名必须与被搬代码里已有的闭包名一致**，否则看起来"编译通过、单测全绿"，
只有真跑请求才炸。

**验证**：`compileall` 过、单测 **21/21**；
- search 17（854 行）/ client 8（266 行）/ health 6（147 行）与旧包 `813c3a4` 逐字节一致；
- mem 21：旧包连跑两次一次 505 行一次 627 行（旧包抖动，上一刀已记）；新包两次都是 627 行、
  自比一致，且与旧包 627 版逐字节一致。

**① 收口情况**：`search()` 从 1,258 行到 **306 行**。八刀：0.6.6 recent/important、0.6.8 fts、
0.6.9 like、0.6.10 title_x/term/exp、0.6.11 评分参数、0.6.12 评分循环。剩下的 306 行是纯编排：
预处理、通道调度、融合、大模型重排、排序截断、交给 `_search_finalize`。

---
## 0.6.11 — 2026-12-13（评分参数区收进 _score_params）

**改了什么**：`search()` 里 101 行「评分参数区」（从 `kind_w/src_w/scope_w` 到 `_utc_now`，含 42 个
一次算好、逐条复用的开关与词表）整块搬进
`_score_params(self, q, policy, channels) -> SimpleNamespace`；调用点两行（`results = []` + `_sp = ...`）。
**`search()`：766 → 666 行**（累计 1,258→666，-592）。

评分循环体里对这批参数的引用改成 `_sp.xxx`（脚本按 42 个名字逐个替换，跳过 `xxx=name` 这种关键字参数
写法，避免把调用参数名改坏）。**判分逻辑一行未改**。

为什么用 `SimpleNamespace` 而不是 dict：调用处读起来仍像局部变量；拼错名字直接 `AttributeError`，
不会像 `dict.get` 那样静默拿到默认值把分算歪。

**两处事故，如实记**：
1. 第一版脚本把 `results = []` 也算进"评分参数"搬走了 —— 它其实是 `search()` 的输出容器，不属于参数。
   一跑就撞出 `expression cannot contain assignment`（关键字参数被替换成 `results=_sp.results`）。
   `git checkout` 回滚后改脚本：把它剔出 body、在调用点重建，并在替换时跳过 `name=` 形式。
2. 脚本往 import 区插 `from types import SimpleNamespace` 时，锚点匹配到了
   `from dataclasses import dataclass, field`，把 `field` 带到了 types 那行，19 个单测当场 import 失败。
   改成 `from dataclasses import dataclass, field` + `from types import SimpleNamespace` 两行后 21/21。

**验证**：`compileall` 过、单测 **21/21**；
- search 17 / client 8 / health 6 与旧包（`e9a8345`）逐字节一致；
- mem 21 出现一次 122 行差异，**追查到是旧包自己抖**：旧包连跑两次，第一次 505 行、第二次 627 行；
  新包两次都是 627 行且自比一致，且与旧包的 627 版逐字节一致。结论：无回归，且新包比旧包稳定。
  （此前的经验是"旧包会抖 3 条 edge"，这次量级大到 122 行，已记进回归集：判回归必须做旧包自比。）

**没做的**：评分循环本身（约 370 行）仍留在 `search()`。它读 `_sp` 之后还要写 `fused/chan_trace`、
拼 `item` 字段，搬它得先把这些输出也收成结构，属下一刀。

---
## 0.6.10 — 2026-12-13（三个小通道一次摘干净）

**改了什么**：`search()` 里三块（共 96 行）各摘成一个方法，调用点 7 行：
- `_chan_title_x(q, tx_w, where, scope, scopes, params)` — 整条标题原样问的直查（T-282/T-289），
  46 行含文档；
- `_chan_term(q, where, params, limit, policy, mode)` — 英文标识符直查（W1-#051/T-292），62 行；
- `_chan_exp(q, where, params, limit, policy)` — 同义扩展低权重通道，26 行。

**`search()`：855 → 766 行**（累计 1,258→766，-492）。

**一个刻意的选择**：`_tx_w`（标题直查通道权重）**没有跟着搬进方法当返回值**，而是留在调用方计算、
当参数传进去。为什么：它在后面的评分循环里还要用（`w *= _tx_w`），如果让通道方法"顺手把一个评分权重
返回出来"，调用点就必须从 dict 里抠，语义会越来越乱。通道方法只回答"这条通道有哪些 id"，
评分用的权重留在评分那一层 —— 这条边界从 0.6.6 到这一刀一直守住了。

**验证**：`compileall` 过、单测 **21/21**、新旧包（`2a82378` vs 本版）四组同请求
（search 17 / mem 21 / client 8 / health 6）**全部逐字节一致**，连此前一直抖的 client 组这次也一致。

**没做的**：评分主循环（约 500 行）仍留在 `search()`。它不是通道，是"每条候选怎么算分"的核心，
搬它要先建一个把所有评分开关收进去的上下文对象，属单独一刀，不跟通道混做。

---
## 0.6.9 — 2026-12-13（模糊通道摘成方法 + 把"从来没通上电"的索引开关补回默认表）

**改了两件事，都写在一起上线是因为第二件必须在同一包里才验得出来。**

**① `like` 通道摘成方法**：`search()` 里 284 行（`# --- 模糊通道（trigram` 到 `# --- 整条标题原样问`
之前）整块搬进 `_chan_like(self, q, where, params, limit, policy, t0) -> dict`，
调用点一行 `channels.update(self._chan_like(...))`。**`search()` 1,138 → 855 行**（累计 1,258→855）。

方法内按顺序做四件事（语义未改）：
1. 口语错字替换 → 切词 → 补同义词 → 短问句二字窗口兜底 → 长词补头尾两字；
2. 长词"标题里有没有"用一条 `MAX(title LIKE ?)` 聚合替代 N 次全表扫（T-336）；
3. 计分权重：`like.rarity`（bg2 二元组 df 做 idf）、`like.anchor_weight`（型号/英文词加倍），两开关默认 0；
4. 取候选：二元组倒排 → 新鲜度 / 变更行数 / 尾部新行三重判定 → 标题候选补齐 → 任何一步不可用退全表，
   每条路都记进 `_like_stat`（idx/usable/used/fallback/fb_hit/fb_empty）。

**② 一个真发现：`like.index.*` 这组从来没通过电。** 代码里 `search_ops`、`scheduler`、`bgindex`
都在读 `like.index.enabled` 等 5 个键，但**默认 policy 表里一个都没定义** —— 实测
`PUT /v1/policy/like.index.enabled?value=true` 返回 **400（键未定义）**。也就是说这条
"二元组倒排"索引分支（约 100 行 + 一个 5 分钟刷新线程 + scheduler 一段）在线上**从未被打开过**，
它历史上那次"303ms→103ms"的实测，当时是靠直接改库开的。
本版把这 5 个键补进默认表（`like.index.enabled` / `max_age_s` / `max_age_hard` / `tail_max` / `churn_max`），
**默认值原封不动（False/900/604800/2000/300）**，行为与 0.6.8 逐字一致；能不能开，等 A/B 实测再定。

**验证**：
- `compileall` 过、单测 **21/21**；
- 新旧包（`653263b` vs 本版）四组同请求：search 17 / mem 21 / client 8 / health 6 逐字节一致
  （client 唯一差异是已知抖动：同一份快照旧包自比也抖那条"端名归并"的位置，内容相同）；
- **倒排分支专项**（`likeidx_cmp.py`：临时库写 policy 行 + `bgindex.build` 建索引 → 8 条查询）：
  `_like_stat` 实测 `idx=1`（走 candidates 成功路径），新旧输出 100 行一致；
- 新库 policy 键数 **142 → 147**，`PUT like.index.enabled=true` 与 `PUT churn_max=500` 均 200。

**没做的**：`exp` 通道（同义扩展）仍在 `search()` 里；`like.index` 要不要真开，未测收益，不开。

---
## 0.6.8 — 2026-12-13（全文通道摘成方法）

**改了什么**：`search()` 里 69 行（`# --- 全文通道` 到 `# --- 模糊通道` 之前）整块搬进新方法
`_chan_fts(self, q, where, scope, scopes, params, limit, policy, t0) -> dict`，调用点变成一行
`channels.update(self._chan_fts(...))`；`search()` **1,207 → 1,138 行**（累计从 1,258 降到 1,138）。

方法里包含两块：
1. `fts MATCH` + scope 解域 + `fts_questions_weight` 两列 bm25（单列老库自动回退 `rank`）；
2. T-271 口头日子直查——问句带「12 月 5 号」时，日期字面命中的条前插到 fts 通道最前
   （原因：拼进 `OR` 后被长正文 bm25 压住，进不了前 150，等于没查）。

**为什么**：`search()` 是 ① 里最大的一处。fts 这一块自包含（只写自己的通道、只读 `where/params`），
搬出去不需要改语义；同时把 `_w` 这个变量彻底关进方法内 —— 历史上 `title_exact`（T-289）和
`title_rare`（T-292）两个通道都因错借外层 `_w` 出过事，现在从结构上不可能再借到。

**验证**：
- `compileall` 通过、AST 解析通过、单测 **21/21**；
- 新旧包（`1b50240` vs 本版）四组同请求比对，`cmp_norm_nolog` 逐字节一致：
  search 17 / mem 21 / client 8 / health 6（行数 854 / 535 / 266 / 147 全同）。
- 重构脚本 `_pclab\tools\refactor_chan_fts.py`（幂等、失败不落盘）留作下次同类搬运参考。

**没做的**：`like` 通道（含 `_like_stat` 闭包）、`exp` 通道仍留在 `search()` 里，下一刀再动。

---
## 0.6.7 — 2026-12-12/13（取名与策略留档）

**改了什么**（三处，全是不改行为的注释/文档）：
1. `db.py` 建 `vec_memory` 虚表处加「名字对照」注释：它是 sqlite-vec 的**热索引**，真源是
   `memory.embedding`，删了不丢数据、只变慢，可从 embedding 重建。
2. `db.py` 的 `oplog` 建表处加注释：`oplog` / `state_audit` / `state_seen` 是**三本审计日志**，
   不参与检索、不算记忆，删了不影响记忆本身。
3. `docs/ops-policy.md` 补两节：四个"名次洗牌类"开关的注入尺子复测（全部零差异）与裁决口径；
   `extract.utility_judge` 实测结论（砍掉 5/7 条用户 decision、留下当天有效的状态条，**不可启用**）。

**为什么**：评估里"同名不同义"这条一直悬着。改名要迁线上库表，代价在数据上；
更划算的做法是让下一个排障的人一眼看到"这个名字指什么"，而不是先翻文档再猜。

**验证**：`compileall` 通过、单测 21/21、新建临时库（`oplog`/`vec_memory` 建表正常、`policy` 142 键）；
注释在 SQL 字符串里用 `--`，SQLite 正常忽略。

**没做的**：改名与迁移（等拍板，倾向只留对照表 + 注释，不动线上库）。

---
## 0.6.6 — 2026-12-12（结构收口：时近 / 推进语 / 重要度三路摘成 `_chan_recent_important`）

**改了什么**：`search()` 里 54 行（两段解释注释 + `recent_gate` + `cont` + `own_gate` + 两个 SQL +
两处 `debug.timing` 埋点）整块搬进 `_chan_recent_important()`，调用点变成一行
`channels.update(...)`。`search()` 从 1,258 行降到 1,207 行。

**为什么**：这三路是"不靠字面命中也无条件并入"的通道，毛病同源（铁律/画像长条、分块、
owner 区会在任何问句上占位），闸门（`scope != 'owner'`、`kind != 'doc_chunk'`、
`channels.skip`）本来就该并排看；搬出来之后，问"为什么这条莫名其妙排第一"只需要看一个方法。

**没动的**：共识门（`channel_gate=consensus`）仍留在 `search()`——它要同时看
vector/fts/like 三路的结果，不属于这三路本身，塞进方法里反而要反向传 channels。

**验证（纯搬运，要求逐字节一致）**：
- `search_cmp` 17 项：新旧（1281a24 vs 本版）归一后一致；新版自比一致
- `mem_cmp`：新版 vs 0.6.5 第二次跑一致（0.6.5 自己跑两次会抖 3 条 edge，是旧包自身的抖动）
- `client_cmp` 8 项、`health_cmp` 6 项：一致
- 单测 21/21、`compileall` 通过

---
## 0.6.5 — 2026-12-12（数据目录收口：11 处写死 `/data` 的读取点统一走 `data_root()`）

**改了什么**：`config.data_root()` 成为"数据目录"的唯一口径（优先 `MNEMO_DATA_DIR`，
否则非 Windows 仍 `/data`、Windows `<cwd>/data`）；以下读取点原来各写一句
`os.getenv("MNEMO_DATA_DIR", "/data")` 或直接写死 `/data`，全部改成调它：

| 文件 | 原来读的 | 现在 |
|---|---|---|
| `api_vis.py` | `/data/maint_key` | `<数据目录>/maint_key` |
| `forgetting.py` | 默认参数 `arch_dir="/data/_archive"` | `None` → `<数据目录>/_archive` |
| `maint_ops.py` | `/data/archive` | `<数据目录>/archive` |
| `scheduler.py` | 默认参数 `data_dir="/data"` | `None` → `<数据目录>` |
| `questions.py` | `or "/data"` | `data_root()` |
| `inject.py` / `profile.py` / `storekit.py` | `persona_names.txt`、`family_names.txt` | `<数据目录>/…` |
| `selfverify.py` | `selfverify_ip.txt` | `<数据目录>/…` |
| `vis_filter.py` | `known_pii.txt`、`mnemo.db`、`DIR` | `<数据目录>/…` |
| `text.py` | `user-dict.json`（错字表/同义词） | `<数据目录>/…` |

**为什么**：0.6.3 只修了"主库 + 可见性清单"，其余 11 处是同一病因：
Windows 上 `/data` 被解释成"当前盘符根"，读不到就**静默走空默认值**——不报错、不崩，
只是功能悄悄没了（维护密钥失效、人格名/家人名不生效、错别字表不加载、归档写到盘符根）。
这类"功能在但等于没上"的缺失最难排查，所以一次收干净。

**验证**：
- 新脚本 `_pclab/tools/verify_data_root.py`：造临时数据目录 + 6 个约定文件，
  逐个函数验证能否读到 → **12/12 PASS**；清空环境变量后 Windows 默认落 `<cwd>/data`
- `compileall` 通过、单测 21/21
- 干净数据目录起服务：`data = <tmp>`、`[vis] ids loaded: sealed=0 digest=0 open=0 owner=0`、
  `F:\data\maint_key` 与 `C:\data` 均不存在（盘符根没被写）

**没改的同类项**：`verify.py`、`modelops.py`、`api_boot.py`、`expand.py` 里出现的 `/data`
都是注释或示例文本，不读文件，保持原样。`vis_filter` 非 Windows 分支仍是 `/data/vis`
（线上行为逐字节不变，部署按 0.6.3 已验）。

---
## 0.6.4 — 2026-12-12（类型闸门落定：不在晋升白名单的候选标 type_gated，队列不再只增不减）

**改了什么**：新增 `extract_v2.gate_unpromotable()`，把 `status='pending' AND action='ADD'` 且
`kind NOT IN extract.promote_kinds` 的候选标成 `type_gated`（保留行与 quote，可复盘）。
`queue_worker` 每 5 分钟跑一次（一次 SELECT + 少量 UPDATE，队列空时成本可忽略）。

**为什么**：`extract.promote_kinds` 设成 `rule,decision` 后，`promote_pending` 的 SQL 只按这两类挑，
`fact` / `event` / `preference` / `profile` **永远选不中**，只能一路停在 pending 等
`extract.pending_ttl_days`（14 天）过期。线上实测：`extract_candidate` 里 405 条 pending，
其中 359 条属于这种死 pending（fact 286 / event 58 / preference 14 / profile 1），
判官给的理由全是"该入库"，但类型闸门把它们拦在门外又不给落定——队列只增不减，
看起来像"判官不干活"，实际是"判决完了没人收尾"。

**验证**：
- 临时库造 3 条（fact / fact / decision），`promote_kinds=rule,decision`：
  第一次 gate → `gated=2`，第二次 → `gated=0`（幂等），`decision` 仍 `pending`
- `compileall` 通过、单测 21/21
- 线上上线后观察：pending 应从 405 降到「只剩 rule/decision 类」的量级

**怎么回收**：以后若放开类型想把这些条目拿回来审：
```sql
UPDATE extract_candidate SET status='pending' WHERE status='type_gated' AND kind='fact'
```

**边界**：`extract.promote_kinds` 为空（旧行为：全部放行）时本函数不动作，保持原样。

---
## 0.6.3 — 2026-12-12（Windows 默认路径：数据与可见性清单落到 ./data，不再写盘符根）

**改了什么**：三处写死的 POSIX 绝对路径，在 Windows 上会被解释成"当前盘符根的 `\data`"：
- `vis_filter.py`：可见性清单目录默认 `/data/vis` → Windows 用 `<MNEMO_DATA_DIR>/vis`；非 Windows 保持 `/data/vis`（NAS 行为不变）
- `config.py`：`Settings.from_env()` 的 `data_dir` 默认 `/data` → Windows 用 `<当前目录>/data`
- `selfverify.py`：`selfverify_last.json` 原写死 `open("/data/selfverify_last.json")` → 跟库放同目录

**为什么**：在 Windows 上实测发现，同一个程序在不同盘符或不同工作目录启动，会读到**不同的库**
（用户侧的观感就是"记忆丢了"），而且会悄悄往 C 盘根目录写清单文件。更严重的一次：
本机 `F:\data\vis` 里留着 212 条真实 `sealed` 清单，新起的服务直接把这些清单读走了——
这意味着"我以为是空库，实际按别人的隐私档在过滤"。

**验证**：
- `compileall` 通过、单测 21/21
- 干净副本目录里直接导入：`VIS DIR = <cwd>\data\vis`、`DATA DIR = <cwd>\data`（不再是 `F:\data\...`）
- 起服务后 `data/mnemo.db` 落在副本目录内，未在盘符根产生新文件
- 线上是 Linux 容器，走 `os.name != "nt"` 分支，行为与 0.6.2 逐字节一致

**没改的（同类但影响小，留给下一刀）**：`api_vis.py` 读 `/data/maint_key`、`forgetting.py` 归档目录、
`maint_ops.py` 的 `/data/archive`、`scheduler.py` 默认参数、`questions.py` 的 `or "/data"`——
这些在 Windows 上"读不到"表现为功能缺失（维护入口不可用），不会把数据写到错误位置，也不会读错别人的库。

---
## 0.6.2 — 2026-12-12（同分兜底从 mem_id 换 rowid：同一查询两次结果逐字节一致）

**改了什么**：两处排序的同分兜底从 `mem_id`（随机 uuid）换成 `rowid`（插入顺序）：
- `term` 通道：`_bags` 的 SQL 带上 `rowid AS rid`，`_seen` 存 `(分数, 最小 rowid)`，排序键 `(-分数, rowid)`
- `opsd` 通道：SQL 带上 `rowid AS rid`，排序键 `(-稀有度分, -importance, rowid)`

**为什么**：`mem_id` 是每次写入新生成的 uuid。同一份语料重建库后 id 全变，同分的两条顺序跟着翻
——`search_cmp.py` 的**新版自比都过不了**（17 项里固定有 15 行 `term` 名次互换 + 分数差），
只能用"旧版自比偶尔也抖"来解释，等于验证工具本身不可信。换成 rowid 后：
- 同一份语料上 rowid 是插入顺序，重建不变 → 测试可比、自比能硬判
- 生产库两次查询本来就是确定的，这一改只是把"隐性随机"换成"显式顺序"
- 这正是 12-04「自己十秒前的操作被当成别的会话」那类问题的同一层土壤：**同分靠 uuid 兜底 = 每次看都不一样**

**验证**：
- 改动后 `search_cmp.py` **新版自比：True**（此前是 False，固定 15 行差异）
- 新版 vs 旧版（0.5.0 包）17 项**归一后逐字节一致**（差异 0 行）——说明这次只换了兜底，没动任何实义排序
- 回归 **21/21**
- 上线后四把尺子 + 11 项接口冒烟全过（见巡检日志）

## 0.6.1 — 2026-12-12（通道方法化：`search()` 从 1,350 行降到 1,294 行，三段通道摘出）

**改了什么**（纯搬家，逻辑逐行未改）：
- 分块召回通道 → `_chan_chunk(q, qvec, direct_ids, limit, where, params, policy)`
- 运维域直通通道 → `_chan_opsd(q, policy, include_ops, scope, scopes)`
- 标题稀词通道 → `_chan_title_rare(q, where, params, scope, scopes, policy, like_terms)`

三段原本挤在 `search()` 中间，其中分块那一段还嵌在向量通道的 `try` 里。摘出时保留了原来的异常路径
（分块不自己 catch，仍由向量那层的 `except` 兜；`opsd`/`title_rare` 的 `try` 与日志文案原样搬进方法内），
所以日志分类与失败行为都不变。

**为什么**：评估报告最痛的一条是"改一处排序要心里同时装着 5 个文件"。`api.py` 已经收到 204 行，
但检索侧仍是一个 1,350 行的函数 + 11 路通道。这一刀先把三段边界最清楚的摘出来，给后面"按通道继续拆"
立个样式：**每段只读 self/参数、只写 `channels[name]`，就能独立成方法**。

**验证**：
- `search_cmp.py` 17 项新旧比对：差异只 15 行，全部是 `score`(8) 与 `term` 名次(7) —— 且**新版自比也出现同样 15 行**，
  证明是已知的同分抖动（`term` 通道内两条同分按 `mem_id` 兜底），不是这刀引入的。
- 回归 **21/21**。
- 上线后判官/题库/留出/注入四把尺子与 11 项接口冒烟全过（见巡检日志）。

**顺手对齐**：`version.py` 注释里的 schema 号从 19 改 20（上一版迁移 20 加了 `recall_trace.chan`）。

## 0.6.0 — 2026-12-12（通道贡献落库：11 路检索通道终于能用数据回答"谁在干活"）

**改了什么**：`recall_trace` 加一列 `chan`（迁移 20，`SCHEMA_VERSION` 19 → 20），每次带 trace 的检索把"这次是哪些通道把条目送上来"一起写进去。形状：

```json
{"vector": {"n": 100, "top": 7, "best": 1}, "fts": {"n": 20, "top": 2, "best": 3}}
```

- `n` = 该通道本次候选条数
- `top` = 该通道的候选进入最终结果几条
- `best` = 该通道给过的最好名次（1 最好）

单条约 300 字节，只在 INSERT 时填；旧行留 `NULL` 照样能读；旧调用方（`recall`、`inject`）不传 `chan`，写 `NULL`。

**为什么**：评估报告点"11 路检索通道谁有贡献无法统计"。此前只有响应里的 `trace` 字段（按 `explain=true` 才返回），从不落库，于是 `recall_trace` 9,295 行里没有任何通道明细 —— "某个通道一直开着但从不产出"只能靠一次改一个值去试（本轮已用 A/B 试过四个，其中三个零贡献）。有了这一列，答案变成一条 SQL：`SELECT chan FROM recall_trace WHERE mode='search'`，按通道聚合 `top` 就知道谁在真干活。

**验证**：
- 本地临时库：`schema_version=20`，一次 search 落下的 `chan` 为 `{"vector":{"n":3,"top":3,"best":1},"fts":{...},"like":{...},...}`，`n/top/best` 三键齐全。
- 回归 21/21。
- 新旧检索响应 **17 项归一后逐字节一致** —— 这一刀只加记录，不改任何返回内容。

**代价与取舍**：trace 行变大（约 +300 字节/条），只对 `trace=true` 的调用生效（GET `/v1/search` 本来就不写 trace，MCP 的 `memory_search` 才写）。不做更细的"每条 × 每通道名次"明细，是因为那会到 KB 级且没人会读；现在这三个数足够做取舍决策。

## 0.5.1 — 2026-12-12（策略键清零死键 + 四个默认关开关的 A/B 定论）

**改了什么**：
1. 线上 `/v1/policy` 从 208 键降到 **206 键**：删掉 7 个历史野键（`dedupe_near`、`fts.engine`、`vec.syn_union`、`bm25.weight`、`pointer_penalty`、`pointer_max_chars`、`ban_offtopic_penalty`）。都是早期 `PUT /v1/policy` 允许写任意键时塞进去、代码 0 引用的行；`store._init_policy` 默认表里从来没有它们，所以新部署的库不会再长出来。
2. `docs/ops-policy.md` 重写死键章节与口径：从"203 键、5 个死键待删"改为"206 键、死键清零、留档备查"，并新增三个规矩（默认关的开关必须带实测记录、删键只走库且先备份、`0` 必须写清是"关"还是"不限"）。
3. `mnemo/version.py` 的 `SHORT` 从 `0.3` 纠正到 `0.5`（一直没跟着次版本号走）。

**为什么**：评估报告点"168 个 policy 键 + 一堆默认关的开关 = 手段堆叠、目标不收敛"。真死键确实存在，但比报告估的少；危害不是占位，而是**让人以为有开关**——`dedupe_near` 在 policy 表里能改，真语义却在 `config.py` 的 Settings 字段里，改它零效果。

**四个默认关开关的实测（单键改、单键测、必须做反向验证）**：

| 键 | 试值 | 注入尺子 89/40 | 题库 | 结论 |
| --- | --- | --- | --- | --- |
| `inject.owner_boost` | 1.0 | 83/90 · 23/40（掉 6 / 15） | — | 明确有害，回滚 |
| `title_rare_boost` | 0.2 | 88/90 · 38/40 | — | 无收益 |
| `like.anchor_weight` | 0.2 | 89/90 · 38/40 | — | 零贡献 |
| `chunk_recall_weight` | 0.3 | 89/90 · 38/40 | 57/62 | 零贡献（关掉复跑仍 57/62） |

**注意那次差点误判**：`chunk_recall_weight` 开 0.3 后题库 57/62，看着比历史 49/62 高 8 题。把权重改回 0 再跑**仍是 57/62**，说明这 8 题来自本轮其它改动，不是分块通道。此后规矩：A/B 必须"开→测→关→再测"，只测一次会把存量变化记到开关头上。

**验证**：删键后 `/v1/policy` 键数 206、`/v1/search?q=mnemo` 正常返 5 条；注入尺子回滚后精确回到 89/90 · 38/40；题库 57/62。

## 0.5.0 — 2026-12-12（第十八刀：启动期分离，api.py 从 2,832 行降到 204 行）

**改了什么**：启动期装配整段搬进 `mnemo/api_boot.py` —— 异常响应翻译（422 说人话）、本机 CORS、只读闸（`MNEMO_READONLY=1`）、四个中间件（残留事务收口 / 来源留痕 / 客户端操作留痕）、调度器与四条后台线程（queue worker、bgindex 保鲜、memtrim、core-risk 巡检）、检索预热。

**api.py 现在是 204 行**，只装：app 创建、身份（Identity）、端名（client names）、`register_boot` / `register_vis` / 七个域注册、`main()`。起点 2,832 行，累计 **-93%**。

**为什么这刀值得单做**：这一堆东西的共同特征是「服务起来那一刻就生效、之后一直挂着」。顺序错了静默出事（中间件嵌套顺序决定谁先看到请求），漏了静默少功能（bgindex 不跑就是 like 通道一直 fallback）。以前它们和路由定义混在同一个 400 行区间，读不出先后关系；现在文件头就写着顺序：CORS → readonly → 残留事务 → 来源留痕 → 操作留痕 →（隐私三档最后加，最外层）。

**验证（47 项响应新旧逐字节一致）**：
- 身份/端名/限流 8 项（`client_cmp`）
- 隐私三档 12 项（`vis_cmp`，含 owner 头配/不配维护密钥、raw 放行、MCP 与日程打码）
- 健康与面板 6 项（`health_cmp`）
- 记忆本体 21 项（`mem_cmp`）

路由 74、中间件 6 个且顺序不变、回归 21/21。
## 0.4.4 — 2026-12-12（第十七刀：健康探针分离）

**改了什么**：`/health` 与 `/v1/panel/{part}` 搬进 `mnemo/api_health.py`。`api.py` 645 → **580 行**（起点 2,832 行，累计 -80%）。

**为什么单拎**：`/health` 是唯一一条「被外部定时器反复打、而且绝不许阻塞」的路由。12-10 那次压测事故的复盘就写在它旁边：容器只有 2 核、cgroup 常态节流，而探针过期时在请求线程里全库计数，结果"探活"自己成了最先喘不过气的那个。把这段连同复盘搬进独立文件后，"为什么这里不能同步查库、要看 counts_age_s"就在同一屏里。

**验证**：6 项响应新旧一致（/health 连打两次、无令牌 /health、面板 who、非法 part、面板无令牌）；路由 74；回归 21/21。
## 0.4.3 — 2026-12-12（第十六刀：隐私三档过滤分离）

**改了什么**：隐私三档出口过滤（维护密钥 / 主人端白名单 / 响应打码中间件）从 `api.py` 搬进 `mnemo/api_vis.py`，`api.py` 757 → **642 行**（起点 2,832 行，累计 -77%）。中间件注册位置不变，仍是第四个中间件之后的那一层。

**为什么单拎**：这一段本身就是事故复盘——11-27 发现"前门锁着后门开着"（只读门 7790 有三档，主口 7788 没有，某些第三方接入走主口能看见全库含私密档），11-28 收紧成"owner 头必须配维护密钥"。规则和复盘放在一起，后来的人不容易把口子又放开。

**验证**：12 项请求新旧一致 —— 默认端（doubao 在白名单）、陌生端、自称 owner 无密钥（不放行）、owner 头 + 正确密钥（放行）、raw + 正确密钥（全放行）、raw + 错密钥（不放行）、检索、单条读、MCP 结果打码分支、日程打码分支、/health 非 JSON 不受影响、清单加载。中间件数 6 个不变；路由 74。

**顺手处理的测试污染**：第一版比对脚本没把 `MNEMO_VIS_DIR` 指到临时目录，`vis.note_level()` 把 4 个测试 id 追加进了真实的 `F:\data\vis\owner_ids.txt`（主人清单）。已按"末尾连续 404"的判据清理掉 4 行（留 1 条存疑的，宁可多一个死 id 也不误删真条目），并备份到 `_pclab\tmp-owner_ids-backup.txt`；脚本已改成指向临时目录，复跑确认真实清单仍是 277 行。
## 0.4.2 — 2026-12-12（第十五刀：MCP 分离 + 修掉唯一的静默缺陷）

**改了什么**：`POST /mcp`（JSON-RPC 主通道）与 `GET /mcp`（能力说明 / 拦 SSE）搬进 `mnemo/api_mcp.py`。`api.py` 747 → **约 730 行**。

**修掉的缺陷（这刀唯一的行为变化）**：MCP 里那层「客户端没自报名字就按 UA 认品牌」的兜底，从上线起就是**坏的**——它引用 `_ua_client`，而这个名字在 `api.py` 里从来没有过定义。每次 MCP 请求都在 try 里抛 `NameError`，被 `except` 吞掉，只留一行 `mcp 端名兜底失败（不影响请求本身）` 的 ERROR。今晚比对时实测确认：旧版跑 `CodeBuddy/2.1` 的 UA，日志里是这行 ERROR；新版正确记成 `codebuddy` 并打印 `mcp-tool name=memory_write client=codebuddy`。

**为什么之前没人发现**：它吞得干净——请求 200、工具照常返回，只是端名一直记成 `unknown` / `mcp`，页面上的「谁在用库」少了一类客户端。

**验证**：11 项 MCP 响应（initialize / tools-list / 自报名字写 / 不自报-UA 认名 / 非法来源改记 / 检索工具 / JSON-RPC 批量 / 坏 JSON 400 / GET 说明 / GET 拦 SSE 405 / 无令牌 401）新旧比对，除检索结果的排序抖动（旧版自比也抖）外完全一致；路由 74；回归 21/21。

## 0.4.1 — 2026-12-12（第十四刀：检索与联想分离）

**改了什么**：6 条取用路由（`POST/GET /v1/search`、`POST/GET /v1/inject`、`/v1/associate`、`/v1/feedback`）从 `api.py` 搬进 `mnemo/api_search.py`。`api.py` 968 → **835 行**（起点 2,832 行，累计 -70%）。

**为什么搬**：这六条是「记忆怎么被拿出来用」的全部出口——群频道为什么看不到主人私事、45 秒注入缓存怎么命中、`limit` 和 `k` 谁优先，原来都埋在 create_app 中间。现在从 search → inject → associate → feedback 顺序读一遍，就是完整链路。

**验证**：17 项请求新旧比对 —— 检索（基本/全参数/GET/limit 优先/野参数）、注入（POST 两次命中缓存、nocache 跳过、GET 带 text、GET nocache）、联想（body 写法/query 写法/缺 id 422/不存在 404）、反馈（正常/404）、无令牌 401；状态码与结构全部一致。**分数与 term 通道计数有小数点级抖动，旧版自己跑两遍也会抖**（随机 mem_id 参与 tie-break），不是本次引入。

**事故（本次自查发现并已修复）**：删除检索段时把夹在中间的 `register_short(...)` 调用一起删了，白板/日程/归档 10 条路由整块消失，路由总数 74 → 60。发现路径是「搬完先数路由」，补回后 74 恢复、回归 21/21。教训：**删除按行号区间做，区间里夹着的装配调用必须逐行确认**；路由总数是最便宜的完整性检查。## 0.4.0 — 2026-12-12（第十三刀：记忆本体分离）

**改了什么**：记忆本体的 7 条路由（`POST /v1/memories`、`/v1/write`、`/v1/memories/batch`、列表、单条、历史、`PATCH`/`DELETE`）从 `api.py` 整段搬进 `mnemo/api_mem.py`。`api.py` 1,146 → **968 行**。

**为什么搬**：这一块是「一条记忆长什么样、进来时 meta 被塞了什么、时间戳怎么归一、分区令牌为什么看到 404」的全部定义。以前它夹在两千多行 create_app 的中间，查一个写入字段得来回翻。现在从写 → 批量 → 列表 → 单条 → 历史 → 改删，顺序读一遍就是完整语义。

**依赖边界**：`register_mem(app, *, store, auth, scoped, guard_write, guard_read, client_of, throttle, client_ip_of, clean_source, guard_encoding, norm_stamp, note_ignored, too_long_warn, inject_cache_clear)` —— 十四个参数全是显式传的，模块内部不碰任何全局。搬完这一块，`api.py` 只剩检索/联想（search/inject/associate/feedback）、MCP over HTTP、前置层（隐私三档、预热、画像巡检、健康）与装配。

**验证（21 项响应逐字节一致）**：全字段写入（source/event_at/raw/meta/tags/pinned）、空内容、时间写法不对、长文、问号条、路径来源清洗、别名口、批量（含一条时间错只丢它自己）、列表/非法 order/野参数、单条/带 touch/历史/改/删/重复删、不存在与硬删 403、无令牌 401 —— 新旧两版归一后完全一致。

**顺带发现的既有小毛病**（未修，记在待办）：`POST /v1/memories` 传空 content 返回 **500**（`ValueError: content is empty` 直接冒到 HTTP 层），按语义应该是 422。这一版原样保留，等单独一轮改。## 0.3.9 — 2026-12-12（含 0.3.8 检索 500 的修复）

**修复的线上故障**：0.3.8 上线后 `GET /v1/search`、`POST /v1/search` 全部 500。根因是第十一刀把检索并发闸那一段（含 `_SEARCH_CONC`、`_SEARCH_WAIT_S`）整段搬进 `api_client.py` 闭包，而 `api.py` 里的 `_gated`（检索闸装饰器）仍在引用这两个名字 → `NameError: name '_SEARCH_WAIT_S' is not defined`。四把尺子没有拦住它：留出尺子与注入尺子是本地直调 store，不走 HTTP，`search` 这条真实路径一次都没被测到。

**修法**：把 `_gated` 也搬进 `api_client.py` 的闭包（它本来就该和检索闸、延迟统计待在一起），`api.py` 里 `_gated = _cl.gated`。修完本地实测 `search` 200、`inject` 第二次 `cached=True`。

**第十二刀（原计划内容）**：内容守卫从 `api.py` 搬进 `mnemo/api_gate.py`——注入短缓存（45 秒 / 纪元失效）、长文提醒、编码守卫（问号条/替换符 400）、时间戳归一、忽略参数说明。`too_long_warn` / `_lossy_text` / `_guard_encoding` / `_norm_stamp` / `_note_ignored` 全部是无状态纯函数，做成模块级，import 即用。`api.py` 1,299 → 1,146 行。

**验证**：七个守卫路径逐项实测——长文 200、问号条 400（带 `x-allow-lossy: 1` 放行 200）、文档类问号条 200 仅记日志、`status=deleted` 这类野参数回 200 + `ignored_params`、同一问句第二次 inject `cached=True`；路由 74；回归 21/21。

**教训**：搬「被闭包引用的状态变量」时，必须把所有引用方一起搬，或者显式别名；只搬定义方会留下静默的 `NameError`。而且尺子的覆盖面比搬家更重要——这次是四把全绿、线上检索全挂。## 0.3.8 — 2026-12-12

内部重构，无行为变化：客户端身份这一层（端名归并表、IP 映射、strict 白名单、端名清洗、写入令牌桶、检索并发闸、延迟分位统计，199 行）从 `api.create_app` 搬进 `mnemo/api_client.py`，以 `make_client_names(settings)` 工厂 + 闭包形态返回一组函数；`api.py` 留同名别名，全站调用点一字不改。`api.py` 1,485 → 1,299 行。

为什么单拎这一块：这一层回答两件事——「这条是谁写的」和「他发得太快了吗」，被全站引用：写入记 source、检索过闸、面板「谁在用」读延迟分位、压测看 503 掉队。原来它散在装配函数中部两百行里，中间还夹着三段实测结论（为什么并发闸是 10 个 / 4 秒、为什么第一版 3 个不够用）——那段推理是这一层最值钱的部分，不该埋进装配代码。

搬法刻意保守：整段原样搬，不拆函数、不改逻辑，只把 `settings` 从闭包外层变成工厂参数。`too_long_warn` 与编码守卫没有跟过来：它们判的是「内容」，不是「谁」。

验证：同一请求序列（health → 带 `x-mnemo-client: trae-cn` 写一条（应归并成 trae）→ 带长路径当端名写一条（应回退）→ 带 `x-mnemo-test` 写一条（应前缀 test:）→ 带 `x-mnemo-via: autoclaw` 写一条 → 按端名列记忆 → 面板谁在用）对新旧实现各跑一遍，8 项响应一致（随机 id 与秒级时间归一后逐字节相同）。另外把环境变量调到最紧（`MNEMO_WRITE_RPS=1`、`MNEMO_SEARCH_CONC=1`）单独测限速：两版都是第一写 200、第二写 429「doubao 写入过快」。路由 74；回归 21/21。
## 0.3.7 — 2026-12-12

内部重构，无行为变化：维护与状态这一组（`/v1/grow`、`/v1/gc`、`/v1/profile`（读/写/批量）、`/v1/ingest`、`/v1/backfill`、`/v1/export`，共 9 条路由 + 2 个辅助函数，164 行）从 `api.create_app` 搬进 `mnemo/api_admin.py`，`register_admin(app, *, store, auth)`。`api.py` 1,644 → 1,485 行。

为什么切它：这一组是「动手改库」的动作——巩固、回收、写画像、灌原文、补词、整库导出。它们都要求主令牌，正常对话里不会被调到，但一旦被调到就是全库级操作。原来它们埋在装配函数中段，读的人翻到之前根本不知道这些入口存在。`_ckpt_wal`（把 -wal 合回主库并报前后体积）与 `_check_source_id`（来源号合法性）随段一起搬。

`register_ops`（`/v1/stats`、`/v1/policy`）仍留在 api.py 装配侧，未混进这份文件。

验证：同一请求序列（grow 干跑 → gc 试跑 → 画像写/批量/读 → 灌库 → 补词 → 导出 5 条 → 无令牌）对新旧实现各跑一遍，9 项响应一致（画像 id 是随机 UUID，归一后逐字节相同）；路由 74 不变；身份层 14 场景全过；回归 21/21。
## 0.3.6 — 2026-12-12

内部重构，无行为变化：闸与反馈这一组（`/v1/inbox/*` 4 条、`/v1/recall`、`/v1/recall/feedback`、`/v1/feedback/stats`、`/v1/conflicts`、`/v1/conflicts/{cid}/resolve`，共 9 条、88 行）从 `api.create_app` 搬进新模块 `mnemo/api_review.py`，`register_review(app, *, store, auth, client_of, alias)`。`api.py` 1,582 → 1,644 行（含搬后净减 88 行与新增注册行，按快照口径 = 1,644）。

为什么切它：这九条路由是「记忆怎么进来、怎么被质疑、怎么被纠正」的全部人工闸口。原来想看清「一条候选从 inbox 放行 → 召回 → 被反馈判错 → 冲突裁决」的链路，要在上千行里逐段拼；现在顺序读一个文件就是闭环。`_audit_inbox` 的留痕（谁放的、哪几条、写库失败不挡主流程）随段一起搬，审计语义没动。

验证：同一请求序列（inbox 全量 → promote/drop 空 ids 422 → expire 试跑 → recall → 反馈 trace 不存在 404 → 反馈统计 → 冲突列表 → 冲突 id 不存在 404 → 无令牌 401）对 HEAD 旧实现与新实现各跑一遍，10 项响应逐字节相同；路由 74 不变；回归 21/21。
## 0.3.5 — 2026-12-12

内部重构，无行为变化：模型配置这一组（`/v1/model/*` 9 条：读当前配置、连通测试、模型清单、保存语言模型、总闸、向量模型信息、换向量模型、线上向量探测、重建进度）从 `api.create_app` 搬进新模块 `mnemo/api_model.py`，`register_model(app, *, store, settings, auth, model_module)`。`api.py` 1,816 → 1,582 行。

为什么单独一块：这是全站唯一能在网页上改配置的地方，也是风险差最大的一组——换语言模型只改三个字符串、立刻生效；换向量模型要删表重建。这两种操作原来挨在相邻的九行里，误点一次就是一个索引重跑。现在它们有一份自己的文件，读这一段就能看清哪些会立刻生效、哪些会重建。

顺带发现的环境变量坑：`Settings.data_dir` 读的是 `MNEMO_DATA_DIR`，不是 `MNEMO_DATA`。我的临时库脚本只设了后者，于是 `data_dir` 落到默认 `/data`（Windows 上解析成 `\data`），把模型总闸写进了真实数据目录 `F:\data\llm_off`。当场删掉该文件并复原；四个冒烟/比对脚本已补上 `MNEMO_DATA_DIR`。这个坑对部署同样成立：只设 `MNEMO_DATA` 的人会发现模型开关/画像/缓存都跑进了 `/data`。

验证：同一请求序列（读配置 → 模型清单 → 向量信息 → 重建进度 → 总闸开/关 → 空保存语言模型 → 换向量模型缺 confirm → 线上向量缺 consent → 无令牌）对 HEAD 旧实现与新实现各跑一遍，10 项响应逐字节相同（`data_dir` 做占位归一）；路由总数 74 不变；身份层 14 场景全过；回归 21/21。
## 0.3.4 — 2026-12-12

内部重构，无行为变化：白板、日程簿、原话归档这一整段（`/v1/short/*` 10 条 + `/v1/plan/*` 4 条，204 行）从 `api.create_app` 搬进新模块 `mnemo/api_short.py`，只留一个 `register_short(app, *, store, ident, client_of)`。`api.py` 2,017 → 1,816 行。

为什么切它：白板/日程是「当下正在发生什么」的唯一入口，也是跨会话记忆的根，改它最频繁；原来它和长期记忆的增删改查、召回、维护、inbox 挤在同一个函数体里，改白板要在一千多行里挑位置。搬走后这一段自带四个依赖（store、身份层、端名识别、请求模型），边界一眼可见。

命名踩坑记录：`mnemo/short_ops.py` 这个名字早已属于 store 的数据层（`ShortMixin`，974 行 SQL），第一版重名把数据层整个覆盖，`ImportError: cannot import name 'ShortMixin'` 当场暴露（已用 `git checkout` 恢复）。HTTP 层最终按既有族名取 `api_short`（与 `api_ops` / `api_models` / `pages` 一致）——同名不同义的代价这里给了一次实测样本。

验证：同一请求序列（写白板 → 读 / 窗口 / 渲染 / 搜索 / 分段 / 清理试跑 / 分诊试跑 / 归档 / 日程写读改 / 不存在的恢复）对 HEAD 旧实现与新实现各跑一遍，14 项响应逐字节相同（时间字段做占位归一）；路由总数 74 前后一致；身份层 14 个鉴权场景全过；回归 21/21。
## 0.3.3 — 2026-12-12

内部重构，无行为变化：令牌与授权层（`auth` / `scoped` / `guard_read` / `guard_write` / `guard_talker` / `bind_talker`，连同专属令牌表与分区令牌文件读取）从 `api.create_app` 搬进新模块 `mnemo/api_auth.py`，做成 `Identity` 类。`api.py` 2,159 → 2,017 行。

为什么切它：这六个函数原来以闭包形式埋在两千行路由里，几乎每个接口都 `Depends` 它们。想问清「到底谁能写、持分区令牌的人能看谁的白板」，只能通读全文——鉴权分四层的毛病就长在这里。现在实现只有一份，`api.py` 只留同名别名，路由上 27 处 `Depends(scoped)` 与 14 处 `guard_talker/bind_talker` 一字未改。

行为边界没动：管理接口（`/v1/stats`、`/v1/policy`）仍只认主令牌，分区令牌照旧 401；分区令牌读白板仍被 `guard_talker` 覆盖成绑定对象、写侧仍只覆盖未指定 `talker` 的条目；专属令牌（`extra_tokens.json`）仍认人但不降权。端名识别（`client_of` / `_client_of_raw`）留在 `api.py`——它靠 IP 映射与 UA 解析，与鉴权不是一件事。

验证：同一份脚本对 HEAD 旧实现与新实现各跑 14 个场景（无令牌/错令牌/主令牌/专属令牌/分区令牌/full-acl、写侧覆盖、读侧覆盖、只读令牌），两版逐项结果完全一致；回归 21/21。
## 0.3.1 — 2026-12-12

内部重构，无行为变化：页面与静态资源路由（`/`、`/start`、`/help`、`/who`、`/panel`、`/star`、`/bench`、`/lib`，125 行）从 `api.create_app` 搬进 `mnemo/pages.py`，`api.py` 2,577 → 2,458 行。

为什么切它：这一段不碰写路径、自己不做鉴权（页面带着令牌去问 `/v1`），只做「把 html 原样吐出去」和「把题库目录当只读站点」，是和路由/鉴权/写路径耦合最少的一块。搬完 `api.py` 里只剩一行注册，位置不变、注册顺序不变。

验证：七个页面响应与源文件逐字节对齐（`/panel` 的 2,065 字节差是 `read_text` 把 CRLF 归一成 LF，旧实现同样如此）；`/start` 动态页 200；回归 21/21。

## 0.3.0 — 2026-12-12

> 12-11 那批「未发版」内容（绿色包、打包脚本、CI Windows 轮次）一并算进这一版，不再单独发号。

### 白板：短期记忆跨会话可读

以前每个会话只能看见自己，于是「十秒前的操作被当成别的会话」。现在白板行首标来源会话，助手的腿从 1 小时放宽到 12 小时，其他端单列；新增 `GET /v1/short/board`，不走 MCP 的入口也能拿到同一份渲染。

### 候选队列：会清空，也会过期

- pending 候选过 14 天自动标 `expired`，夜审晋升前先清扫，不再只进不出。
- 自动晋升只放行 `rule` / `decision` 两类，fact / event 留人工——九成候选是过程碎屑。

### 写入即入队：从「隔夜」到「一分钟级」

白板一写就入队（毫秒级、不调模型）；独立线程每 15 秒看一次，某个会话静默满 45 秒就抽增量，端到端实测约 80 秒进候选。夜跑保留作兜底，`MNEMO_QUEUE=0` 可整体回退。

### 抽取只认主人自己的话

- 入队与夜跑都加 `talker == owner` 过滤（会话级）。
- 会话文本按三档标注说话人：`助手` / `主人` / `对方`；提示词明确要求对方的话只能写成「某人说」，不能写成「用户提出」。

跨链泄露是这么发现的：群聊 24 行被抽成 32 条候选，2 条进了长期库。已硬删，并把上面两层过滤补上。

### 结构收口

- `_search_finalize` 的 23 个位置参数收成 `SearchCtx`。
- 面板统计（图谱/时间线/运营榜/质量/谁在查，260 行）从 `api.py` 搬进 `mnemo/panel_ops.py`；`api.py` 2,832 → 2,577 行。
- 判官回归 #3 从必过清单挪到抖动观察名单——它会在两次上线之间来回翻，每次上线带一条假的失败告警。

### 版本可核对

`/health` 新增 `version` 与 `schema` 两个字段。代码回滚了但库已迁移，就会看到「version 变小、schema 不变」的组合，不必再靠猜。

### 开源发布

开源仓 `masker-hash/mnemo` 只放记忆库本体（不含人格/情绪那条链），单提交干净史。README 补「判官」一节：默认不开、三档配置优先级、影子模式、超时建议。

### 新增（12-11 未发版）：Windows 绿色免安装包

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














**更正（上线后核对线上 policy 时发现，同日 23:42）**：上面「从来没通过电」的说法只对**新部署**成立。
线上库 `like.index.enabled` **本来就是 True**（历史上直接改库设的），线上 210 个 policy 键里有它。
所以准确表述是：**线上一直在跑倒排分支，但默认表没定义这 5 个键 → 新装出来的库改不了、等于关**。
这也让本次重构多了一层验证：线上走的就是 `candidates()` 成功路径，0.6.9 上线后四把尺子全过
（判官 exit=0、题库 57/62、留出 43/58、注入 89/90·38/40、冒烟 11/11），等于在真实路径上验过。
