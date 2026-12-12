# 遗忘：为什么先做"冷层"，不做删除

## 一句话

库里的条分四层走：`active`（参与召回）→ `cold`（不参与召回，但仍可查）→ `archived`（归档）→ `deleted`（真删）。
**只在中间加了一层 `cold`，删这一步始终留给人。**

## 为什么不做自动删除

1. 删了不可恢复。用户明确要求：删表、删键、迁库、删备份都要他一句话。
2. "长期没被问过"不等于"没用"。一句"我对海鲜过敏"可能半年没被问，但下次吃海鲜时它是救命的。
3. 真正的问题往往不是"条太多"，而是"资料和记忆共用一个池子"。删掉资料治不了这个病。

## 冷层判据（`scripts/ops/freeze_cold.py`）

```
state='active'
AND last_access_at IS NULL        -- 从建库起一次都没被召回
AND created_at < 今天 - N 天       -- 默认 N=90
AND (scope GLOB 'ext:*' OR kind IN ('doc','doc_chunk'))   -- 默认只碰"外部资料"
```

最后一条是关键：**默认不碰主人的话**（rule / insight / preference / event）。
加 `--all-scopes` 才会连主人记忆一起算，那是要人签字的事。

不加 `--apply` 就是试算，只打印候选与分布。

## 实测：2026-12-13，冷掉 1109 条，两把尺子零变化

线上库现状（当日）：`memory` 15,336 行，`active` 3,249（主人记忆 1,026 / 外部资料 951 / 文档 467 / 其他 805），
`deleted` 11,061、`archived` 903、`cold` 3。

候选（N=7 天）：**1,109 条**，其中 `doc` 432、`insight` 410、`doc_chunk` 267，
按 scope 是 `ext:edgeever` 902、`ops:config` 207。

逐个转 `cold` 后：

| 尺子 | 转之前 | 转之后 |
|---|---|---|
| 题库 82 题 | @1 60 / @3 77 / @5 81，假题硬答 14/14 | **一样** |
| 留出 58 题 | 43/58 = 74.1% | **43/58 = 74.1%** |
| 注入 · 89 组 | 89/90 | 第 1 次 85/90、第 2 次 **89/90**（抖动，见下） |
| 注入 · 40 组 | 38/40 | 第 1 次 36/40、第 2 次 **38/40**（同上） |

注入这两组第一次跑出来是 85 / 36，看着像掉了；**同侧连跑第二次就是 89 / 38**，与基线一致。
这类尺子本来就会抖（同一份库、同一份题，两次结果差 4 题），所以判回归必须同侧自比，
不能拿"跑一次的结果"直接对基线。（接口冒烟没跑：冷层只改数据状态，不碰任何接口。）

结论：这 1,109 条确实**从不参与召回**（判据里的 `last_access_at IS NULL` 是真的），冷掉它们不动任何指标。
反过来说，这也证明"active 里 34% 是僵尸条"——它们占索引、占存储、占候选预算，但不产生价值。

## 回滚

动手前先导快照：

```bash
python scripts/ops/dump_state.py /data/mnemo.db /data/state-snapshot-YYYYmmdd.csv
```

要还原，把快照里 `state` 抄回去即可（`id` 唯一，逐行 UPDATE，不涉及删除）：

```bash
python scripts/ops/restore_state.py /data/mnemo.db /data/state-snapshot-YYYYmmdd.csv           # 试算
python scripts/ops/restore_state.py /data/mnemo.db /data/state-snapshot-YYYYmmdd.csv --apply   # 真还原
```

本次快照在 `_pclab/state-snapshot-20261213.csv`（15,336 行）。

## 为什么不接进定时任务

`scheduler` 里已经有 `forgetting.purge`（归档）那条线。冷层**刻意不接**，理由是：
一旦接上，"多久没人问就冷掉"会变成一个没人看的默认值，新装库第一次跑就可能把用户的资料批量冷掉。
现在它是一个**人主动跑的命令**，跑完看数字、看两把尺子，再决定下一轮。

等这套判据在线上跑过几轮、阈值定下来，再考虑接进节拍。
