# 名字对照表（同名不同义，2026-12-12）

**这份文档解决什么**：同一个词在库里指好几样东西，排障时多花的那一小时基本都花在
"他说的是哪个"上。这份表把最容易混的几组钉死：**读到某个名字，就先按这里的定义理解，
不许自己猜**。

规矩：以后写文档、写注释、写交接，提到这些名字必须带限定词（`表名` 或 `表.列`），
不许裸说"记忆""索引""审计""向量"。

---

## 1. 真源 / 索引 / 加速（三层，一份数据三个名字）

| 名字 | 是什么 | 能不能删 | 怎么认 |
| --- | --- | --- | --- |
| `memory` 表 | **唯一真源**，一条记忆一行 | 不能 | 备份就是复制 `mnemo.db` |
| `vec_index` | sqlite-vec 的**热索引**（虚拟表），从 `memory.embedding` 重建；旧名 `vec_memory`（0.6.14 起改名，老库启动时自动迁移） | 能，重建即可 | 删了不影响数据，只影响速度 |
| `bg2` / `bg2_meta` | block-group 加速结构（按块预取） | 能，重建即可 | 纯粹为少扫页 |

**判据**：任何"数据好像丢了"的问题，先看 `memory` 表；`vec_index`（旧名 `vec_memory`）/`bg2` 缺了只会慢，不会丢。

## 2. 三个"向量"名字

| 名字 | 是什么 | 维度/用途 |
| --- | --- | --- |
| `memory.embedding` | **BLOB 列，向量真源（冷备）** | 换后端、重建索引都从它来 |
| `vec_index`（旧名 `vec_memory`） | 索引（热），`sqlite-vec` 用 | 检索时真正扫的是它 |
| ~~`memory.embedding_large`~~ | 另一维度/另一模型的列（1024 维） | **2026-12-13 已清列**（0.6.50） |

2026-12-12 实测：`db.py` 注释写的是"向量只是索引，真源仍是 `memory.embedding` BLOB"，
这句话是对的，但名字看不出区别——所以要靠这张表。

**`embedding_large` 的真实状态与结局（12-13 已拍板清掉）**：
- 它只在 `MNEMO_LARGE=1` 且模型目录（`MNEMO_LARGE_DIR`，默认 `<models>/bge-large-zh-v1.5`）存在时
  才会创建 `store.large`；线上从来没有这个环境变量 → `self.large = None` → **大模型重排整段不跑**。
- 该列非空 **569 条**（4096 字节 = 1024 维 float32，共 2.2 MB），其中 active 182 条 —— 全是历史遗留。
- 主向量 `memory.embedding` 是 **15,231 条 / 2048 字节（512 维）**，对应 `bge-small-zh-v1.5-int8`。
- **处置：清**（主人 12-13 拍板）。代码删了四处——`db._init_large_col` 不再建列、
  `search_ops` 的重排段、`search_vec._large_sims`、`store` 的 `LargeReranker` 装载；
  线上 `ALTER TABLE memory DROP COLUMN embedding_large`，并删 `large_pool` / `large_weight` 两键。
  要再引入"第二向量通道"，重新做一遍即可，别再把它当默认配置。

## 3. 两本"审计"（都是日志，都不是记忆）

| 名字 | 记什么 | 谁在写 | 保留 | 行数（12-13 实测） | 状态 |
| --- | --- | --- | --- | --- | --- |
| `oplog` | 写操作流水（谁在什么时候写了什么） | 代码（`db.log_op` 一族） | 30 天 | 85,284 | 活 |
| `state_audit` | 状态变更审计（active→cold→archive 等） | **SQL 触发器**：`trg_state_au_upd` / `trg_state_au_del`（挂在 `memory` 上） | 30 天 | 45,800 | 活 |
| ~~`state_seen`~~ | 已见去重缓存（按天） | **没人写** | —— | 155,568 | **2026-12-13 已 DROP**（先导 CSV） |

两本都**不在检索路径上**（`forgetting.py` 原话）。清日志不影响记忆，影响的是"事后能不能复盘"。

**2026-12-13 核查（把"三本都是活的"这个印象纠正过来）**：
- `state_audit` 的写入点是**触发器**，代码里 `grep state_audit` 只看到注释和清理，别因此判它死
  （最后一条 `2026-12-13 00:36` 就是 0.6.15 上线那次状态变更写的）；
- `state_seen` 代码里**没有任何 INSERT**，实测「今天 0 行，发一次检索也不增加」——
  15.5 万行全是 11-27 到 12-12 的历史遗留。主人 12-13 给了"删"这句话，
  已导出 `_archive/state_seen-20261213.csv` 后 `DROP TABLE`；代码侧同步去掉了
  清理清单、体检清单与 `state_seen.keep_days` 默认项（0.6.49）。
  它**不是整库体积的大头**：占 **13.0 MB**（表 7.0 + 索引 6.1），整库 192.1 MB，约 6.8%。

**另一个要说清的数字（12-13 用 `scripts/ops/checkup.py` 实测）**：

| 项 | 占用 | 占整库 |
| --- | --- | --- |
| `memory` 表 | 86.3 MB | **48%**（真正的大头：正文 + 冷备向量） |
| `fts_data` + `fts_content` | 18.8 MB | 10% |
| `oplog` | 11.6 MB | 6% |
| `vec_index` 分片 | 10.0 MB | 5% |
| ~~`state_seen`~~ | 13.0 MB | 已删（12-13 DROP） |
| `state_audit` + 索引 | 6.2 MB | 3% |

**结论要改**：想压库体积**先看 `memory` 表本身**（删/归档/瘦身），日志只占约 22 MB（12%）。
之前"先看日志清理节奏"的说法是没量过体积时拍的，按这张表纠正。
三本日志合计 28.7 万行，`active` 只有 2,141 条（日志:记忆 ≈ 134:1）——行数比很吓人，
但每行很小，别再按行数估体积。`memory_history` 1,194 行、`conflict`、`gate_log` 都远小于这三本。

想知道当下体积，别背这张表（会变），跑 `runtime\python.exe scripts\ops\checkup.py data\mnemo.db`。

## 4. "记忆"这一个词，指四样东西

| 裸说"记忆"时可能指 | 实际对象 | 在哪 |
| --- | --- | --- |
| 长期条 | `memory` 表一行 | `/v1/memories` |
| 白板 | `short_talk` / `short_archive` | `/v1/short` 一族 |
| 画像 | `profile` 表 + `scope=owner` | 注入前置 |
| 文档块 | `memory` 里 `kind=doc_chunk` 的行 | 分块召回 |

**以后说"记忆"必须带限定**：长期条 / 白板 / 画像 / 文档块。

## 5. 候选 / 正式 / 待审

| 名字 | 阶段 | 谁写 |
| --- | --- | --- |
| `extract_candidate` | 候选（还没进库） | 抽取器 |
| `inbox` | 被闸门拦下、等人看 | 写入闸门 |
| `memory` | 正式条（`state=active`） | 晋升 / 直接写 |

流水线：抽取 → `extract_candidate` → 闸门 → `memory` 或 `inbox`。

## 6. 历史与冲突

| 名字 | 是什么 | 区别 |
| --- | --- | --- |
| `memory_history` | 归档快照（含 revision、valid_from/valid_to） | 只追加，不参与检索 |
| `conflict` | 两条记忆互相矛盾的记录 | 是"关系"，不是"内容" |

## 7. 轨迹与闸门日志

| 名字 | 是什么 | 谁写 |
| --- | --- | --- |
| `recall_trace` | 每次注入/检索的 query、item_ids、used_ids | 服务端 |
| `gate_log` | 写入闸门的判定记录 | 写入侧 |

`recall_trace` 是唯一能算"注入命中率"的地方（`used_ids` 回传 1.9% 那个指标就在这里）。

## 8. scope 的重名（最常混）

| scope | 含义 | 特殊规则 |
| --- | --- | --- |
| `owner` | 关于用户本人（人 + 家当） | 不衰减、不进容量淘汰，免疫 1.0 |
| `persona` | 角色/人格程序的分区 | 不打时近折扣，但**没有** owner 那种免疫 |
| `sys` / `ops` / `ops:config` | 运维与配置 | 不进普通检索排序前段 |
| `bench` | 评测 | 不该进 active（P0-7 待修） |
| `legacy-meow` | 历史分区名（旧库迁入） | 只是历史标签，**不是功能名** |

---

## 待办（不阻塞，但迟早要动）

1. ~~`memory.embedding_large` 开或清~~ —— 12-13 拍板**清**，列、`_large_sims`、重排段、`large_pool/large_weight` 全删（0.6.50）。
2. ~~`state_seen` 与 `oplog` 的边界~~ —— 12-13 已随 `state_seen` DROP 一并消失；只剩 `oplog` 一本操作流水。
3. `legacy-meow` / `free` / `default` 这些历史 scope 名，应在给外行的文档里列成"看到这些别慌"。
4. 两本日志约 13 万行、约 18 MB；`memory` 表本身占 86 MB（48%）。
   想压体积先看 `memory`（见第 3 节那张实测表），别再按"日志行数"估。
5. 线上 `policy` 表里 `state_seen.keep_days` 这行还在（代码已不读），等统一清死键时一并删。
