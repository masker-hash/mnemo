# 包内运维四件套：怎么跑、看什么、什么时候别跑

绿色包里带 `scripts\ops\` 四个脚本，全是**只读或需显式 `--apply`** 才动手的，
解压后不用装 Python，用包里自带的运行时即可。下面以 Windows 解压到 `D:\mnemo` 为例。

## 先认清两个东西

- `runtime\python.exe`：包内自带的 Python，不读系统环境（`PYTHONHOME` 之类一概不用管）。
- `data\mnemo.db`：你的库。**所有命令都只指这一个文件**，指错了就是在查别人的库。

命令统一形态（在解压目录里开 PowerShell 或 cmd）：

```
runtime\python.exe scripts\ops\<脚本>.py data\mnemo.db [参数]
```

## 一、体检（每天没事就可以跑，纯只读）

```
runtime\python.exe scripts\ops\checkup.py data\mnemo.db
```

输出五段，各有各的读法：

| 段 | 读什么 |
| --- | --- |
| 文件 | 库多大。`-wal` 明显偏大（>20 MB）说明很久没合并 |
| 谁占地方 | 前 10 张表/索引。`memory` 最大是正常的（正文 + 向量都在里面） |
| 关键表行数 | `memory` 是总条数（含 deleted/archived，不是"可用条数"） |
| 状态分布 | `active` 才是参与召回的；`deleted` 是墓碑，只占空间 |
| 保留期可删量 | 三张日志表按 policy 保留期该删多少行 |
| 只涨不跌 | 最后一行日期离今天多远，判断这张表还在不在写 |

**最容易被误读的一句**：`可删 0 行` 不等于"清理坏了"——如果你的库才建了三周，
30 天/90 天保留期根本覆盖不到任何行。要先看"最早"那一列。

## 二、拍快照（改任何状态之前先做）

```
runtime\python.exe scripts\ops\dump_state.py data\mnemo.db
```

默认写到 `data\_archive\state-<时间>.csv`，一行一个 `id,state`。
这是"改坏了能一键还原"的唯一依据，**别删**。

还原（先不加 `--apply` 试算，确认条数一致再加）：

```
runtime\python.exe scripts\ops\restore_state.py data\mnemo.db data\_archive\state-xxxx.csv
runtime\python.exe scripts\ops\restore_state.py data\mnemo.db data\_archive\state-xxxx.csv --apply
```

## 三、冷层（让久未召回的"外部资料"退出召回，不删）

```
runtime\python.exe scripts\ops\freeze_cold.py data\mnemo.db
```

不带 `--apply` 只打印候选（按 kind 与 scope 分组）。确认候选对，再加 `--apply`。

- 默认只碰 `scope` 以 `ext:` 开头或 `kind` 是 `doc`/`doc_chunk` 的条，**不碰主人的话**；
- `--all-scopes` 才会连主人记忆一起算，这是要人签字的事；
- 转冷时会给这条打 `meta.keep_cold`，**没有这个标记的冷层条会被下一轮 gc 捞回 active**
  （2026-12-13 修的老问题，详见 `docs/forgetting.md`）。

## 四、什么时候别跑

- 容器/服务正在写的时候跑 `freeze_cold --apply`：会出现"刚转冷就被别的写操作改回"的错觉，
  先停写或接受抖动。
- 跑 `restore_state --apply` 前没拍快照：还原本身不可撤销。
- 想让 `checkup` 告诉你"该删表了"——它只统计，不判断。删表/删键/迁库这类事一律要人拍板。

## 五、验包（拿到了 zip，但不确定它是不是"能跑的那一版"）

```
runtime\python.exe scripts\ops\verify_package.py <zip路径> [--keep]
```

它做 13 项检查，全部通过才算合格：

1. 条目数 > 3000（少了说明打包时漏拷）；启动.bat / runtime\python.exe / mnemo\api.py / mnemo\version.py / 使用说明.txt 必须在；
2. 包里没有 `.bak` / `.orig` / `.log`（这类东西会让人分不清哪个才该信任）；
3. 包名里的版本 == 包内 `version.py` 的 `VERSION`；
4. 用**包自带的** runtime 解压起服务（不读系统 Python）；
5. `/health` 通、版本一致、`write` 成功、`search` 能读回。

`--keep` 保留解压目录，出问题时进去看。打包脚本压缩后会自动跑它，
所以正常下载的包不用再手动验；这个命令是给"别人发来的包"和"想查旧包"用的。

## 六、写入基准用例（改 `remember()` 之前必须先跑它）

```
runtime\python.exe scripts\ops\golden_write.py --check scripts\ops\golden_write_baseline.json
```

它会在一个**全新空库**里按固定顺序写 12 条（覆盖：普通写入、精确重复、近似合并、问句形态、
含密码的脱敏、封档标签、owner 画像、强制不去重、带 quote 与来源行号、长文、自动关联、延迟提交），
然后把"库的关键状态"归一化（随机 id 换成 m1/m2…、去时间戳、边只记类型与数量）后比对。
逐字节一致才算通过；不一致会打出差异行，退出码 1。

**为什么要它**：`remember()` 375 行，写入合并跨 4 层。没有这个对拍，拆它就是拿线上数据赌。

**两条使用约束**：
- 基线是在 `bge-small-zh-v1.5-int8` 上生成的。**换模型（维度或精度）后要先 `--out` 重新生成基线**，
  否则"近似合并"的判定会在阈值边界上抖；
- 边（edge）只比"类型与数量"，不比端点：`temporal`（时间邻近）与 `semantic`（向量邻近）
  的端点依赖真实时钟与浮点序，同一份代码两次跑都会落到不同条目上（实测指向 m1 或 m3）。
  这是既有性质，不是回归。

## 六·补、搜索基准用例（改排序/折叠/出口整形之前先跑它）

```
runtime\python.exe scripts\ops\golden_search.py --check scripts\ops\golden_search_baseline.json
```

与写入基准同一个思路，换个方向量：**同一份库、同一批查询，响应逐字节比对**。
铺库固定 12 条（近似重复、定义型标题、数值冲突、owner 私有、封档、运维单、归档条、外部素材），
跑 15 条查询（普通、定义型、私有、冲突、运维、时间、外部素材、空命中、限定 scope、大 k、
归档开/关、with_profile），把随机 id 换成 m1/m2… 后比对。

**归一化只抹两类东西**，都写着原因：
- 时间字段（`created_at` / `last_access_at` / …）抹成 `<ts>`：两次跑差几秒，不该卡住比对；
- `recent` 通道的**名次**只记"有没有"（`channels.recent` 与 `trace.recent` 都如此）：
  固定库是同一秒批量写入，recent 按时间排序时多条同值，位次依赖同值行的实际顺序，
  两次跑会差 1~2 名（实测 3→4）。这是既有性质，不是回归；位次本身交给题库尺子量（那边是真实历史数据）。

**所以它能测什么、不能测什么**：
- 能测：命中集合、其它通道名次、score、标题加成（`title_x`）、父条折叠、出口闸（归档条是否漏出）、
  `include_archived` / `scope` / `with_profile` 的开关效果；
- 不能测：recent 位次、耗时。

## 六·补二、注入基准用例（改 `inject.py` 任何一段之前先跑它）

```
runtime\python.exe scripts\ops\golden_inject.py --check scripts\ops\golden_inject_baseline.json
```

固定 16 条铺库，16 组注入参数（wide / strict / 非信息 / 笔记意图 / 规矩题 / 凭据题 / 多主体 /
时间意图 / owner 域 / 群聊 / 群聊私事 / 紧预算 / 属性问句 / 聚合问句 / 笔记密集 / 反思条），
输出**整个响应**逐字节比对——包括 `count` / `chars` / `skipped_*` / `reason`，
因为这些正是"预算有没有少给、门有没有拦错"的证据。

2026-12-13（0.6.42）用它兜住 `inject.build` 的拆分（641 → 343 行 + 三个函数），
顺带补了 `skipped_agg`（属性问句剔反思聚合，两组实测 =1）与笔记密集三组。
**已知未覆盖**：低分笔记被限到 1 席（`NOTE_CAP`）——现有三条都过 0.35，走的是放宽档。

两个已知口径：
- **wide 会把 `max_chars` 抬到至少 1500**（`cap_chars = max(max_chars, 1500)`），所以紧预算只能用 strict 量；
- `trace_id` 与 `took_ms` 不参与比对（前者每次新生成，后者必然抖）。

## 六·补三、开场包对拍（改 `recall(mode="open")` 之前先跑它）

```
set MNEMO_DB=<一份库副本>
python _pclab\tools\open_snapshot.py --out before.json --limit 6
```

开场包是"新会话第一屏"，但三件基准都不盖它——`golden_inject` 量的是 `inject.py`，
`golden_search` 量的是按问句检索，`recall(mode=open)` 是第三段独立 SQL。改它之前先把
改前的输出存成 `before.json`，改完再存 `after.json`，两段逐条看差异。

2026-12-13（0.6.47）第一次用它就抓到两件事：6 条「最近写入」里 5 条是
`test:audit` 的「audit-probe 写入吞吐测试第 19 条」；踢掉脚手架后又换成 3 条
`doc_chunk` 的表格行。开场包当时的内容是自测残渣 + 文档片段，不是主人的世界状态。
配套单测 `scripts/test_recall_open.py` 守住三条：脚手架域不进、文档块不当"最近事"、
「进度·」只取最新一条。

## 附：术语对照（免得把三本审计当成记忆）

`oplog`（谁改了什么）、`state_audit`（状态迁移流水，由触发器写）。
两张都是日志，**不是记忆**，删了不影响召回。
`state_seen`（已见去重缓存）2026-12-13 已从线上库 **DROP**（先导出 CSV），体检与清理清单里
也一并去掉——看到旧文档还提它，按"已删"读。
