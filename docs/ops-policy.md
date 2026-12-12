# 策略键全景（2026-12-12 实测，2026-12-13 补登 13 键）

**这份文档解决什么**：`/v1/policy` 有 **210 → 223 个键**（0.6.26 补登后），其中一部分代码根本不读、一部分长期是 0/off。
"手段堆叠、目标不收敛"的具体形态就在这张表里。以后新加键，必须能在这张表里说清"
谁读它、默认值为什么是这个、什么条件下会变"。

数据来源：线上 `/v1/policy` 全量导出（`_pclab/policy-live-20261212.json`），
再对主仓 `mnemo/*.py` 做字面引用扫描。扫描口径是"键名原样出现"，所以：
动态拼出的键（`"extract." + x`）会被误判为死键——本表列出的键已逐个复核过，不是拼接产物。

> **12-12 晚复核结果（本版更新）**：键数 208 → 206，**死键已清零**。
> 两批共清掉 7 个野键（都是历史 `PUT /v1/policy` 塞进去的、代码 0 引用的行）：
> 第一批 `dedupe_near`、`fts.engine`（本次新清，备份 `_bak_policy_wild_20261212.json`）；
> 第二批 `vec.syn_union`、`bm25.weight`、`pointer_penalty`、`pointer_max_chars`、
> `ban_offtopic_penalty`（早前已清，本次复核确认库里已无）。
> 复核脚本：`_pclab/tools/drop_wild_policy.py`、`drop_dead_policy5.py`；扫引用：
> `Select-String mnemo/*.py` 逐个键确认 0 次命中才动手。
> 结论：评估报告说的"至少 5 个死配置"是真的，目前已全部清除；`store._init_policy`
> 默认表里从来没有这些键，所以新部署的库不会再长出它们。

---

## 一、判定规则

| 判定 | 依据 | 处置 |
| --- | --- | --- |
| **活** | 键名在代码里出现，被 `policy.get(...)` 读 | 保留 |
| **死** | 键名在 42 个 `.py` 里 0 次出现，且不是拼接产物 | 下次发版窗口从 DB 删掉 |
| **0/off** | 值本身是 0 / False / off / 空 | 逐键写"为什么关、开的条件"，不许留白 |
| **未登记** | 代码 `policy.get("x", 默认)` 在读，但 `store._init_policy` 默认表里没有 | 补进默认表（0.6.26 已补 13 个） |

---

## 一½、未登记键（0.6.26 补齐，13 个）

**这类键比死键更隐蔽**：死键是"没人读"，未登记键是"读了但不让你调"。
`PUT /v1/policy/<key>` 对未登记键直接回 `400 unknown policy key`，
而它仍靠 fallback 在参与打分 —— 于是"代码里有开关"这句话，在接口上是假的。

**怎么找出来的**（2026-12-13）：

1. 用 `ast` 扫 `mnemo/*.py` 里 `policy.get(...)` / `policy[...]` 的**字符串字面量**参数，
   得到"真·直接读者"；
2. 拉线上 `/v1/policy` 全量键；
3. 求差集。差集里再用"源码是否原样出现该串"分成两类：
   **真死键**（源码 0 次出现）与**间接读者**（走 `_days(key)` / `cfg(key)` 这种变量传参）。

结果：真死键 **0 个**（与 12-12 的清零结论一致，这次用 ast 复核更硬）；
间接读者 50 个（都活着）；**未登记但代码在读 13 个**，全部补进默认表，值等于代码里的 fallback：

| 键 | 值 | 读它的地方 | 作用 |
| --- | --- | --- | --- |
| `scene_open_w` | 0.6 | `search_ops._search_finalize` | 「（场景开场）常驻助手」条降权 |
| `like.title_weight` | 0.8 | `search_ops._chan_like` | like 通道标题命中的折算权重 |
| `lowinfo_vector_w` | 0.35 | `search_ops.search` | 低信息问句时 vector 乘数 |
| `lowinfo_like_w` | 0.5 | 同上 | 低信息问句时 like 乘数 |
| `lowinfo_fts_w` | 1.4 | 同上 | 低信息问句时 fts 乘数 |
| `lowinfo_cont_w` | 1.3 | 同上（`cont` 通道） | 推进语问句时「最近待办」乘数 |
| `profile.prepend_min_conf_strong` | 0.70 | `search_ops._profile_prepend` | 主体强度 ≥5.5 时的置顶门槛 |
| `profile.head_subject_gate` | 1.0 | 同上 | 事实行主体须在问句出现 |
| `profile.howto_demote` | "on" | 同上 | 操作类问句把档案条压低 |
| `profile.direct_min_score_asked` | 3.0 | `search_ops._search_finalize` | 问句带「我」时查档案事实的最低分 |
| `dedupe.exact_always` | "on" | `write_ops.remember` | 正文精确重复一律合并 |
| `extract.promote_min_chars` | 8 | `extract_v2._promote_cfg` | 晋升最短正文 |
| `grow_cluster_max` | 10 | `growth.run` | 成长聚簇成员上限 |

守护测试：`scripts/test_policy_registered.py`（27 项：键在默认表里 + 值对 + 源码真在读）。

---

## 二、死键清单（已清零，留档备查）

下表 7 个键在 42 个 `.py` 里 0 次出现，其中 5 个已于本次复核前从 DB 删除、2 个本次删除。
`/v1/policy/{key}` 只有 PUT、没有 DELETE，所以删除只能走库（脚本见开头的两个 `drop_*.py`）。

| 键 | 原值 | 复核方式 | 说明 | 状态 |
| --- | --- | --- | --- | --- |
| `vec.syn_union` | False | 搜 `syn_union` → 0 次 | 同义词并集实验残留 | 已删 |
| `bm25.weight` | 0 | 搜 `bm25.weight` → 0 次；`bm25` 只有 SQL 函数名与注释 | 旧词法通道参数，已换 fts2 | 已删 |
| `pointer_penalty` | （无值/空） | 搜 `pointer` → 0 次 | 指向性惩罚实验残留 | 已删 |
| `pointer_max_chars` | （无值/空） | 同上 | 同上 | 已删 |
| `ban_offtopic_penalty` | （无值/空） | 搜 `offtopic` 只命中 `diary_offtopic_penalty` | 名字不同，实际生效的是 `diary_offtopic_penalty` | 已删 |
| `dedupe_near` | `0.96` | 真语义在 `config.py` 的 Settings 字段，`write_ops.py` 读 `self.s.dedupe_near` | policy 表里的这行是影子，改它不生效 | **12-12 已删** |
| `fts.engine` | `"trigram"` | 只在 `db.py:360` 注释里出现 | 同上，引擎选择走 env `MNEMO_FTS` | **12-12 已删** |

删除后 `/v1/policy` 从 208 → 206 键，检索/写入冒烟正常（`/v1/search?q=mnemo` 返 5 条）。
备份：`/data/_bak_policy_wild_20261212.json`（容器数据目录）。

---

## 三、21 个 0/off 值：按"语义"分三类

### A. 有意关（有明确理由，别当病灶）

| 键 | 值 | 理由 |
| --- | --- | --- |
| `extract.nightly_promote` | **1（12-12 开）** | 原来是 0（只收候选不落库）。观察期结束：队列 127 条只进不出、24h 晋升 0，改开。配套 `promote_kinds=rule,decision` + `promote_daily_cap=30` + `promote_fresh_share=0.5`，只放行判断标准与决策两类，每晚最多 20 条（`nightly_promote_limit`），日上限 30 |
| `extract.pending_ttl_days` | **14（12-12 新增）** | 候选寿限：pending 超 14 天自动标 `expired`，保留行与 quote 可复盘。实测 127 条里九成是"今晚干了什么"的过程碎屑，放着只会堵队列 |
| `extract.promote_kinds` | **`rule,decision`（12-12 新增）** | 自动晋升的 kind 白名单，空 = 全部（旧行为）。fact/event 留人工，因为环境事实与过程记录混在一起，靠关键词分不干净 |
| `extract.promote_daily_cap` | 0 | **0 = 不限**，不是关；真正限制靠 `nightly_promote` |
| `extract.queue_on_write` | **1（12-12 第31层）** | 白板写入即入队，抽取不再等到凌晨。设 0 退回纯夜跑；入队只是毫秒级 upsert，不调模型 |
| `extract.queue_tick_sec` / `queue_quiet_sec` | **15 / 45** | 抽屉程每 15 秒看一次队列；会话静默 45 秒才抽（等这段话说完，避免抽半句）。quiet 调小延迟更低但半成品更多 |
| `extract.queue_batch` / `queue_promote_limit` | **3 / 5** | 一轮最多处理 3 个会话、晋升 5 条；后者仍受 `promote_daily_cap` 日配额与 `promote_kinds` 白名单夹紧 |
| `extract.queue_owner_only` / `extract.owner_only` | **1（12-12 第32层）** | 只抽主人自己的话。起因：qq 群会话被入队后抽出 32 条候选、2 条当场进库，内容是别人（对方/某人）在群里说的——跨链泄露。设 0 退回"凡是白板都抽" |
| `retention_purge` | False | 不做物理删除，只到墓碑为止（保守） |
| `tune_auto_apply` | False | 调参结果只建议、不自动写回 |
| `grow_auto_consolidate` | False | 成长合并需人工确认 |
| `owner_in_important` / `owner_in_recent` | False | 画像不参与 important/recent 通道，避免刷屏 |
| `debug.timing` | off | 调试计时默认关 |
| `channels.skip` | 空 | 没有要跳过的通道 |

### B. 0 = 旧行为 / 不限（2026-12-12 深夜已逐个回代码确认，不再"待确认"）

| 键 | 值 | 读法 |
| --- | --- | --- |
| `extract.window_turns` | **12（12-13 由 0 改）** | `max(0, …)` 的语义是：0 = 不分窗、只取最近 10 轮（手动/排查用）；12 = 按 12 轮/窗覆盖整段会话。**12-13 之前这里的分叉很坑**：nightly 日任务在 `window<=0` 时会兜底成 `NIGHTLY_WINDOW=12`，于是同一个键"手动路径=10 轮、夜跑路径=12 轮"，读配置的人看不出来。现在默认表、代码 fallback、夜跑兜底三处统一为 12，0 只留"排查用"一个意思 |
| `inject.snip_lines` | 0 | **已确认（2026-12-12 深夜）**：`inject.py:1112` 注释写明 0 = 老的"查询词窗口"，1 = 句子打分（数值/结论优先）。是**取窗方式**的选择，不是"摘要行数" |
| `extract.promote_fresh_share` | 0.5 | 配额内新鲜条占比；0.5 = 一半给新鲜候选、一半给旧候选 |

### C. 被评估点名的"上线了但等于没上"（要单独决策）

| 键 | 值 | 影响 | 现状 |
| --- | --- | --- | --- |
| `extract.utility_judge` | 0 | 抽取候选不做价值判断，垃圾候选直接进队列 | **已实测不可开**（两次独立实测，见三·补三） |
| `extract.semantic_dedupe` | 0 | 抽取阶段不做语义去重，靠晋升前 `batch_dedupe` 兜 | **已实测无收益**（两次开跑，并重均为 0，见三·补三） |
| `inject.owner_boost` | 0 | 注入时不给 owner 区加成，画像条靠普通排序 | **已实测，维持 0**（见下） |
| `channel_gate` | off | 通道入口闸整体关闭（问句不命中就不产生 term/title/opsd 键） | 关着 |
| `title_rare_boost` | 0 | 标题稀词通道权重 0 = `title` 通道实际不产出 | **已实测，维持 0**（见下） |
| `chunk_recall_weight` | 0 | 分块召回权重 0 = `chunk` 通道实际不产出（虽已有 9,256 条 `doc_chunk`） | **已实测零贡献，维持 0**（见下） |
| `like.anchor_weight` | 0 | like 通道不做锚点加成 | **已实测，零贡献，维持 0**（见下） |

这 7 个每开一个都会改检索结果分布，**必须单开、单测、单看题库分**，不能打包开。

---

## 三·补 三个排序开关的 A/B 实测（2026-12-12 晚）

**方法**：`PUT /v1/policy/{key}?value=X` 改线上单键 → 跑 `pwsh 上线.ps1 -InjectOnly`
（只跑注入尺子，不动线上代码）→ 比"差几题" → 立即 PUT 回原值复跑，确认精确回到基线。
基线：注入 89=**89/90** · 40=**38/40**。

| 键 | 试的值 | 89 题 | 40 题 | 判定 |
| --- | --- | --- | --- | --- |
| （基线，回滚后复跑） | 0 | 89/90 | 38/40 | — |
| `inject.owner_boost` | 1.0 | **83/90** | **23/40** | **明确有害**，掉 6 / 15 题，立即回滚 |
| `title_rare_boost` | 0.2 | 88/90 | 38/40 | 掉 1 题，在噪声内但方向为负，无收益 |
| `like.anchor_weight` | 0.2 | 89/90 | 38/40 | **与基线逐题相同**，零贡献 |
| `chunk_recall_weight` | 0.3 | 89/90 | 38/40 | 注入不变；题库 57/62，**关掉复跑仍 57/62** → 零贡献，维持 0 |

`chunk_recall_weight` 这次差点误判：开 0.3 后题库 57/62（历史基线 49/62），看起来 +8 题。
但**把权重改回 0 复跑，仍是 57/62**，证明这 8 题提升来自本轮其它改动（白板跨会话 /
写入即入队 / 第 32 层），不是分块通道。教训：**A/B 必须做反向验证**（开→测→关→再测），
只做"开→测一次"会把存量变化记到开关头上。

结论：这四个加分/通道开关在当前库与题集上，"开"不会更好——`owner_boost` 会把主人条顶掉答案，
另外三个的加减分被其它通道吸收。所以它们保持 0 **不再算"上线了但等于没上"，而是"实测无用的预留"**；
以后要么删掉实现、要么给出能证明有效的具体值，不许再默认挂着。判据模板可直接复用：
`PUT → -InjectOnly / -BenchOnly → 开 → 测 → 关 → 再测 → 差 > 2 才算真信号`，单键单测，不许打包。

---

## 三·补二 四个"名次洗牌类"开关的复测（2026-12-12 深夜）

**方法**：`PUT /v1/policy/{key}?value=X` 改线上单键 → 跑 `_pclab\t18\inj_measure.py 3 600 0.12 1 both`
（注入尺子 89+40 题，带 `x-mnemo-nocache` 跳过 45 秒缓存）→ 立即 PUT 回原值复跑。
基线：89=**89/90** · 40=**38/40**、字数均值 768 / 615。

| 键 | 试的值 | 89 题 | 40 题 | 字数均值 | 判定 |
| --- | --- | --- | --- | --- | --- |
| `owner_in_important` | true | 89/90 | 38/40 | 768 | **零差异**（逐题相同，含补词样本） |
| `owner_in_recent` | true | 89/90 | 38/40 | 768 | **零差异** |
| `inject.snip_lines` | 1（句子打分） | 89/90 | 38/40 | 773（+5 字） | **命中零差异**，只正文多 5 字 |
| `channel_gate` | consensus | 89/90 | 38/40 | 768 | **零差异** |

**为什么全零**：这四个开关改的是"名次分布"（owner 条占不占位、recent/important 要不要过共识门、
正文取窗方式），而注入尺子只看"top3 里有没有金标"且字数封顶 600 —— 名次在中段洗牌它看不见。
题库 pass@1 能看见，但题库有 ±3 题的重建噪声，单次差异无法证伪。

**裁决口径（写死，别再反复试）**：
- 四个一律保持默认（`false` / `0` / `off`），理由不是"没上"，而是**默认路径已被 4 把尺子长期验证，
  改成另一条分支没有可测量的收益**。
- 要翻案必须拿出"题库同一夹具跑 3 遍、3 遍都 ≥4 题"的证据，否则不许改。
- `owner_in_important` 的历史证据仍有效：评估阶段 Q22/Q84 各掉一个第一名（pass@1 43→41），方向为负。

**还剩 3 个检索尺子测不出的开关**（`extract.utility_judge` / `extract.semantic_dedupe` /
`extract.window_turns`）：它们在**抽取侧**生效，注入与题库两条尺子都碰不到，得有"抽取专用回归集"
（同一段会话 → 数候选条数 / 判垃圾率）才能裁决。在拿到那份回归集之前一律保持默认，
不要用"开一下看看"代替验证。

**回归集已建（2026-12-12 深夜，内部文档 `抽取回归集.md`，含会话 id 不入开源仓）**，
首个实测结论：`extract.utility_judge` **不可启用**——24 轮会话基线 ADD 15 条里 7 条是用户
`decision`，开判官后只剩 2 条（砍掉 5 条用户决定、留下 1 条"当天有效"的状态条），方向是反的。
要开的前置条件（decision 保留率 ≥80% 且 event 砍掉率 ≥50%）已写在该文档第 4 节。

---

## 三·补三 抽取侧三开关的实测与处置（2026-12-13）

**方法**：NAS 容器内 dry 跑，同一会话只改一个变量，`--dry` 不写库、不推 cursor，
所以可以反复跑。样本会话 38459987132251394（24 轮 owner，窗=1/3）。

| 配置 | 候选 | ADD | 跨窗重复(DROP) | 耗时 |
| --- | --- | --- | --- | --- |
| window=0，第 1 次 | 29 | 6 | 0 | 45.2s |
| window=0，第 2 次 | 20 | 8 | 0 | 7.7s |
| window=12，第 1 次 | 39 | 4 | 5 | 91.4s（3 窗） |
| window=12，第 2 次 | 62 | 14 | 7 | — |
| `--dedupe`，第 1 次 | 10 | 0 | 0（并重 0） | — |
| `--dedupe`，第 2 次 | 27 | 6 | 0（并重 0） | 53.0s |

三个结论，都是"照表处理"，不再挂着当悬念：

1. **`extract.window_turns` 12-13 起默认 12**。理由不是"A/B 更好"，是原值 0 在两条路径上
   含义不同（夜跑兜底 12、手动路径 10 轮）。统一后 0 只剩排查用途。
   顺带观察：分窗会在候选阶段产生 5~7 条跨窗重复，被现有 0.85 Jaccard 挡在落库前，
   这部分开销可接受；真正的代价是模型调用 ×3、耗时翻倍。
2. **`extract.semantic_dedupe` 维持 0，理由是"开了也不合并"**。两次 `--dedupe` 的
   "并重"都是 0——这批 ADD 之间确实没有同义重复。它每场多一次模型调用却换不来合并，
   属"实测无用的预留"；等哪天夜里 ADD 多且重复率高再复核，不现在开。
   第 1 次候选只有 10/ADD 0 是抽取抖动（并重 0 说明不是 dedupe 砍的），不能记到开关头上。
3. **`extract.utility_judge` 维持 0，两次独立实测方向相反**（12-12 ADD 15→2，
   12-13 基线本身降到 ADD 6/8）。判官砍的是 `decision`、留的是"当天有效"的状态条，
   前置条件未满足前不许开。

**关于"抖动"的记法**：同一会话同配置两次跑，候选 29 与 20、ADD 6 与 8；window=12 两次
ADD 4 与 14。单次差异不能当"提升 X%"，只能当方向。这条比任何绝对值都重要。

---

## 四、规矩（从这轮起执行）

1. **新键三件套**：谁读它（文件:函数）、默认值、开/关的条件。缺一件不许合。
2. **半年不动就进死键清单**：每季度扫一次，代码 0 引用的直接进第二节。
3. **0 值必须写语义**："0=关" 还是 "0=不限" 要在键本身或本文档里写死，禁止靠猜。
4. **不许用"开关存在"当"功能上线"**：一个默认关的开关，在对外口径里只能算"预留"。
5. **默认关的开关必须带一条实测记录**（试过什么值、掉几题、为什么仍是 0），
   没有记录的算技术债，季度清扫时按"删实现或补证据"二选一处理。
6. **删键只走库、必须先备份**：`/v1/policy` 无 DELETE；脚本 `_pclab/tools/drop_*.py`
   统一先 dump 到 `/data/_bak_policy_*.json` 再删，删完立刻跑一次 search 冒烟。

---

## 五、11 路通道谁在干活：`recall_trace.chan` 怎么读（2026-12-12 起）

0.6.0 起，每次**带 trace 的**检索（`POST /v1/search` 的 `trace=true`、MCP `memory_search`、
`recall`）会把通道贡献写进 `recall_trace.chan`。GET `/v1/search` 本来就不写 trace，所以面板
直连请求不在里面。

形状（单条约 300 字节）：

```json
{"vector": {"n": 100, "top": 5, "best": 1},
 "like":   {"n": 100, "top": 4, "best": 1},
 "fts":    {"n": 5,   "top": 1, "best": 5},
 "opsd":   {"n": 2,   "top": 1, "best": 1},
 "graph":  {"n": 0,   "top": 1, "best": 1},
 "exp":    {"n": 8,   "top": 0, "best": 0}}
```

- `n` = 该通道本次候选条数（`graph` 的 n 恒为 0，它是加分的，不产候选）
- `top` = 该通道候选进入最终结果几条 → **看这个判断"有没有用"**
- `best` = 该通道给过的最好名次（1 最好，0 = 没进结果）

**判据（先看 30 次以上再下结论）**：
- `top/n` 长期为 0 → 通道开着但不产出，按第三节 C 类处理（关掉或删实现）
- `n` 恒为 0 → 通道压根没跑（多半是门控条件没满足，不是"没用"）
- `best` 常年 1-2 → 这是主力通道，别动它的权重

一条现成的聚合（在容器里跑）：

```sql
SELECT json_extract(chan, '$.vector.top') AS v_top FROM recall_trace WHERE chan IS NOT NULL;
-- 逐通道汇总要展开 JSON，用下面这段 python 更快
```

```python
import json, sqlite3, collections
con = sqlite3.connect("/data/mnemo.db")
agg = collections.Counter(); tops = collections.Counter(); n_run = 0
for (chan,) in con.execute("SELECT chan FROM recall_trace WHERE chan IS NOT NULL"):
    d = json.loads(chan); n_run += 1
    for k, v in d.items():
        agg[k] += 1
        if v.get("top"): tops[k] += 1
for k in sorted(agg, key=lambda x: -tops[x]):
    print("%-10s 上场 %5d 次，有进结果 %5d 次（%.0f%%）" % (k, agg[k], tops[k], 100.0 * tops[k] / max(1, agg[k])))
```

**第一次实盘样本**（2026-12-12 20:34，问「记忆库备份怎么恢复」，k=5）：
vector 100→5、like 100→4、fts 5→1、opsd 2→1、graph 0→1、exp/recent/important 0 进结果。
这条正好印证第三节：`exp`/`recent`/`important` 在这类问题上是零贡献的，而 `opsd`（运维直通）
虽然只 2 个候选，却实打实送进来 1 条第 1 名。
