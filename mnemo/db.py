"""SQLite 存储层：单文件真源 + 结构版本迁移 + 向量索引（sqlite-vec / numpy 双后端）。

设计取舍（为什么是 SQLite 而不是 Neo4j / Milvus / Qdrant）：
1. NAS 是低功耗 x86（4 核 Celeron J3455 / 10GB 内存），跑图数据库 + 向量库常驻进程
   会吃掉 1GB 以上内存并引入 3 个故障点；
2. 长期记忆的首要风险是"数据搬迁困难"，而不是"检索吞吐不够"。个人规模（<10 万条）
   用 SQLite + 精确 kNN 的召回质量反而更高（无近似损失），且整库就是一个文件，
   `cp mnemo.db` 即完成迁移，天然满足"换方案便于转移"的约束；
3. 向量只是索引，真源仍是 `memory.embedding` BLOB —— 任何向量后端（sqlite-vec、
   numpy、将来换 Qdrant/pgvector）都能从真源一键重建，这就是"索引可丢弃"原则。
"""
from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger("mnemo.db")

SCHEMA_V1 = r"""
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS memory (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL DEFAULT 'fact',
    scope           TEXT NOT NULL DEFAULT 'default',
    title           TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL,
    content_norm    TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    tags            TEXT NOT NULL DEFAULT '[]',
    entities        TEXT NOT NULL DEFAULT '[]',
    source          TEXT NOT NULL DEFAULT 'user',
    actor           TEXT NOT NULL DEFAULT '',
    importance      REAL NOT NULL DEFAULT 0.5,
    confidence      REAL NOT NULL DEFAULT 0.8,
    pinned          INTEGER NOT NULL DEFAULT 0,
    access_count    INTEGER NOT NULL DEFAULT 0,
    useful_count    INTEGER NOT NULL DEFAULT 0,
    useless_count   INTEGER NOT NULL DEFAULT 0,
    revision        INTEGER NOT NULL DEFAULT 1,
    state           TEXT NOT NULL DEFAULT 'active',
    retention       REAL NOT NULL DEFAULT 1.0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    last_access_at  TEXT,
    stored_at       TEXT NOT NULL,
    valid_from      TEXT,
    valid_to        TEXT,
    superseded_by   TEXT,
    consolidated_into TEXT,
    deleted_at      TEXT,
    embedding       BLOB,
    embed_model     TEXT,
    meta            TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_memory_scope_state ON memory(scope, state);
CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory(kind);
CREATE INDEX IF NOT EXISTS idx_memory_hash ON memory(content_hash);
CREATE INDEX IF NOT EXISTS idx_memory_importance ON memory(importance DESC);
CREATE INDEX IF NOT EXISTS idx_memory_last_access ON memory(last_access_at);
CREATE INDEX IF NOT EXISTS idx_memory_state_retention ON memory(state, retention);
-- 2026-12-05（W1-#118）：检索时筛选条件恒为 state IN (active,cold) + scope 排除，
-- 走 (state, scope) 覆盖索引比全表扫快约 1.5 倍（33ms→22ms/次）。
CREATE INDEX IF NOT EXISTS idx_memory_state_scope ON memory(state, scope);

CREATE TABLE IF NOT EXISTS edge (
    id             TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    target_id      TEXT NOT NULL,
    relation       TEXT NOT NULL,
    weight         REAL NOT NULL DEFAULT 0.5,
    evidence       TEXT NOT NULL DEFAULT '',
    meta           TEXT NOT NULL DEFAULT '{}',
    valid_from     TEXT NOT NULL,
    valid_to       TEXT,
    invalidated_at TEXT,
    created_at     TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_edge ON edge(source_id, target_id, relation);
CREATE INDEX IF NOT EXISTS idx_edge_source ON edge(source_id, relation);
CREATE INDEX IF NOT EXISTS idx_edge_target ON edge(target_id, relation);
CREATE INDEX IF NOT EXISTS idx_edge_weight ON edge(weight DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    content,
    questions,
    tokenize = 'trigram'
);

-- 【名字对照】下面 oplog / state_audit 是"两本审计"，都是日志，都不是记忆：
--   oplog      写操作流水（谁在什么时候写了什么），30 天【代码写，活】
--   state_audit 状态变更审计（active→cold→archive 等），30 天【**SQL 触发器**写：
--              trg_state_au_upd / trg_state_au_del 挂在 memory 上；代码里搜不到 INSERT 是正常的】
-- 它们不参与检索、不进备份语义，删了不影响记忆本身。详见 docs/naming-map.md。
-- 2026-12-13（0.6.49）：第三本 state_seen（已见去重缓存）已从线上库 DROP。
--   它自 2026-12-12 起就没有任何写入点，只被清理逻辑空扫；15.5 万行、13 MB，
--   留着只会让下一个人以为"有个去重缓存在用"。本文件不再建这张表，代码里也不再引用。
CREATE TABLE IF NOT EXISTS oplog (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    actor     TEXT NOT NULL DEFAULT '',
    op        TEXT NOT NULL,
    target    TEXT NOT NULL DEFAULT '',
    detail    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_oplog_ts ON oplog(ts);

CREATE TABLE IF NOT EXISTS feedback (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    verdict   TEXT NOT NULL,
    weight    REAL NOT NULL DEFAULT 1.0,
    query     TEXT NOT NULL DEFAULT '',
    note      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_feedback_mid ON feedback(memory_id);

CREATE TABLE IF NOT EXISTS reflection (
    id         TEXT PRIMARY KEY,
    ts         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    summary    TEXT NOT NULL DEFAULT '',
    input_ids  TEXT NOT NULL DEFAULT '[]',
    output_id  TEXT,
    stats      TEXT NOT NULL DEFAULT '{}',
    status     TEXT NOT NULL DEFAULT 'done'
);

CREATE TABLE IF NOT EXISTS policy (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT ''
);
"""

# 迁移步骤列表：以后加字段只需追加 (version, sql)，启动时自动补齐，
# 并在 oplog 留痕。这既保证"可演进"，也保证老库可无损升级。
MIGRATIONS: list[tuple[int, str]] = [
    (1, SCHEMA_V1),
    (2, "CREATE INDEX IF NOT EXISTS idx_memory_created ON memory(created_at DESC);"),
    (3, "CREATE INDEX IF NOT EXISTS idx_memory_consolidated ON memory(consolidated_into);"),
    (
        4,
        # P1 待裁决队列：冲突判定结果落在这里，影子模式也写（status=shadow），
        # 保证"判定可审计"先于"判定可执行"。
        "CREATE TABLE IF NOT EXISTS conflict (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  ts TEXT NOT NULL,\n"
        "  kind TEXT NOT NULL DEFAULT '',\n"
        "  scope TEXT NOT NULL DEFAULT '',\n"
        "  new_id TEXT NOT NULL DEFAULT '',\n"
        "  old_id TEXT NOT NULL DEFAULT '',\n"
        "  verdict TEXT NOT NULL DEFAULT '',\n"
        "  sim REAL NOT NULL DEFAULT 0,\n"
        "  reason TEXT NOT NULL DEFAULT '',\n"
        "  status TEXT NOT NULL DEFAULT 'pending',\n"
        "  resolved_at TEXT,\n"
        "  resolved_by TEXT NOT NULL DEFAULT '',\n"
        "  resolution TEXT NOT NULL DEFAULT '',\n"
        "  detail TEXT NOT NULL DEFAULT '{}'\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_conflict_status ON conflict(status, ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_conflict_new ON conflict(new_id);\n"
        "CREATE INDEX IF NOT EXISTS idx_memory_source ON memory(source);\n"
        "CREATE INDEX IF NOT EXISTS idx_memory_updated ON memory(updated_at DESC);\n",
    ),
    (
        5,
        # P0.5 写入闸（2026-11-24）：inbox 缓冲区 + 判定日志。
        # 判 drop/inbox 的条目在 gate.mode=on 时进 inbox 保留 30 天，可事后捞回。
        "CREATE TABLE IF NOT EXISTS inbox (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  ts TEXT NOT NULL,\n"
        "  content TEXT NOT NULL,\n"
        "  content_hash TEXT NOT NULL,\n"
        "  scope TEXT NOT NULL DEFAULT 'default',\n"
        "  source TEXT NOT NULL DEFAULT '',\n"
        "  actor TEXT NOT NULL DEFAULT '',\n"
        "  gate_score REAL NOT NULL DEFAULT 0,\n"
        "  gate_reason TEXT NOT NULL DEFAULT '',\n"
        "  gate_stage TEXT NOT NULL DEFAULT 'rule',\n"
        "  status TEXT NOT NULL DEFAULT 'pending',\n"
        "  reviewed_at TEXT,\n"
        "  promoted_id TEXT,\n"
        "  meta TEXT NOT NULL DEFAULT '{}'\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status, ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_inbox_hash ON inbox(content_hash);\n"
        "CREATE TABLE IF NOT EXISTS gate_log (\n"
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "  ts TEXT NOT NULL,\n"
        "  mid TEXT NOT NULL DEFAULT '',\n"
        "  stage TEXT NOT NULL DEFAULT 'rule',\n"
        "  verdict TEXT NOT NULL DEFAULT '',\n"
        "  score REAL NOT NULL DEFAULT 0,\n"
        "  reason TEXT NOT NULL DEFAULT '',\n"
        "  latency_ms INTEGER NOT NULL DEFAULT 0\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_gate_ts ON gate_log(ts DESC);\n",
    ),
    (
        6,
        # P1-B 事实层（2026-11-24）：把"型号/参数/价格/尺寸/端口/日期"从长文档里拆成键值行。
        # 检索时按 subject_key + attr_key 精确命中，不再指望向量从 2699 字里捞答案。
        "CREATE TABLE IF NOT EXISTS profile (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  subject TEXT NOT NULL,\n"
        "  subject_key TEXT NOT NULL,\n"
        "  attr TEXT NOT NULL,\n"
        "  attr_key TEXT NOT NULL,\n"
        "  value TEXT NOT NULL,\n"
        "  unit TEXT NOT NULL DEFAULT '',\n"
        "  valid_from TEXT,\n"
        "  valid_to TEXT,\n"
        "  source_id TEXT NOT NULL DEFAULT '',\n"
        "  source_kind TEXT NOT NULL DEFAULT 'extract',\n"
        "  confidence REAL NOT NULL DEFAULT 0.8,\n"
        "  created_at TEXT NOT NULL,\n"
        "  updated_at TEXT NOT NULL\n"
        ");\n"
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_profile ON profile(subject_key, attr_key, valid_from);\n"
        "CREATE INDEX IF NOT EXISTS idx_profile_subject ON profile(subject_key);\n"
        "CREATE INDEX IF NOT EXISTS idx_profile_attr ON profile(attr_key);\n"
        "CREATE TABLE IF NOT EXISTS alias (\n"
        "  term TEXT PRIMARY KEY,\n"
        "  canonical TEXT NOT NULL,\n"
        "  kind TEXT NOT NULL DEFAULT 'subject',\n"
        "  weight REAL NOT NULL DEFAULT 1.0\n"
        ");\n",
    ),
    (
        7,
        # 反馈闭环（2026-11-24）：每次 recall 落一条 trace，客户端回传"实际用了哪几条"，
        # 才能算"注入被引用率"。没有 trace 时 feedback 表永远只有人工点赞，指标无从谈起。
        "CREATE TABLE IF NOT EXISTS recall_trace (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  ts TEXT NOT NULL,\n"
        "  mode TEXT NOT NULL DEFAULT '',\n"
        "  client TEXT NOT NULL DEFAULT '',\n"
        "  query TEXT NOT NULL DEFAULT '',\n"
        "  item_ids TEXT NOT NULL DEFAULT '[]',\n"
        "  item_count INTEGER NOT NULL DEFAULT 0,\n"
        "  used_ids TEXT NOT NULL DEFAULT '[]',\n"
        "  used_count INTEGER NOT NULL DEFAULT 0,\n"
        "  verdict TEXT NOT NULL DEFAULT '',\n"
        "  note TEXT NOT NULL DEFAULT '',\n"
        "  resolved_at TEXT\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_trace_ts ON recall_trace(ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_trace_resolved ON recall_trace(resolved_at);\n",
    ),
    (
        8,
        # 短记忆流水（2026-11-27）：跨会话、跨入口的"刚才说了什么"。
        # 单独一张表，不建向量、不进 FTS、不参与 search，只在明确翻流水时读。
        # 过期时间写在行上（expire_at），清理按行判定，便于不同来源用不同 TTL。
        "CREATE TABLE IF NOT EXISTS short_talk (\n"
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "  ts TEXT NOT NULL,\n"
        "  client TEXT NOT NULL DEFAULT '',\n"
        "  role TEXT NOT NULL DEFAULT '',\n"
        "  content TEXT NOT NULL,\n"
        "  session_id TEXT NOT NULL DEFAULT '',\n"
        "  seg TEXT NOT NULL DEFAULT '',\n"
        "  expire_at TEXT NOT NULL,\n"
        "  meta TEXT NOT NULL DEFAULT '{}'\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_short_ts ON short_talk(ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_short_expire ON short_talk(expire_at);\n"
        "CREATE INDEX IF NOT EXISTS idx_short_seg ON short_talk(seg);\n",
    ),
    (
        9,
        # 短记忆按对象分开（2026-11-27）：一条流水要说得清"这是谁跟她说的话"。
        # talker 语义：QQ 上是对方 QQ 号（群聊也记具体那个人）；
        #              豆包/电脑端是 owner（都是主人在用）；摘要是 owner。
        # 旧数据留空串表示未标注，读的时候只有主人档能看到，不会串到别人那儿去。
        "ALTER TABLE short_talk ADD COLUMN talker TEXT NOT NULL DEFAULT '';\n"
        "CREATE INDEX IF NOT EXISTS idx_short_talker ON short_talk(talker, ts DESC);\n",
    ),
    (
        10,
        # 日程簿（2026-11-27）：定下来的事单独记，不再靠从 24 小时流水里捞。
        # day 用 YYYY-MM-DD；status: planned / done / cancelled。
        "CREATE TABLE IF NOT EXISTS plan (\n"
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "  day TEXT NOT NULL,\n"
        "  time_text TEXT NOT NULL DEFAULT '',\n"
        "  item TEXT NOT NULL,\n"
        "  place TEXT NOT NULL DEFAULT '',\n"
        "  status TEXT NOT NULL DEFAULT 'planned',\n"
        "  talker TEXT NOT NULL DEFAULT 'owner',\n"
        "  source TEXT NOT NULL DEFAULT '',\n"
        "  note TEXT NOT NULL DEFAULT '',\n"
        "  created_at TEXT NOT NULL,\n"
        "  updated_at TEXT NOT NULL\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_plan_day ON plan(day, status);\n"
        "CREATE INDEX IF NOT EXISTS idx_plan_talker ON plan(talker, day);\n",
    ),
    (
        11,
        # 原话归档（2026-11-27，记忆分层阶段一）。
        # 白板 short_talk 按 expire_at 物理删除（2026-12-13 实测：主人原话 4380 小时=半年、
        # 助手回复 360 小时=15 天，见 storekit.SHORT_TTL_HOURS*；旧注释写的"24 小时"早已作废）。
        # 删之前先搬到这张表留 90 天（policy: short.archive_days 可调），到期真删。
        # 用处：①每条长期记忆能指回原话 ②以后换更好的模型/改判定标准，能把过去
        # 三个月的原话重新提一遍。字段照抄 short_talk，另加 archived_at 记入档时刻。
        # 唯一索引 uq_sarch：同一条被捞回白板又过期时不重复入档。
        "CREATE TABLE IF NOT EXISTS short_archive (\n"
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "  ts TEXT NOT NULL,\n"
        "  client TEXT NOT NULL DEFAULT '',\n"
        "  role TEXT NOT NULL DEFAULT '',\n"
        "  content TEXT NOT NULL,\n"
        "  session_id TEXT NOT NULL DEFAULT '',\n"
        "  seg TEXT NOT NULL DEFAULT '',\n"
        "  expire_at TEXT NOT NULL,\n"
        "  meta TEXT NOT NULL DEFAULT '{}',\n"
        "  talker TEXT NOT NULL DEFAULT '',\n"
        "  archived_at TEXT NOT NULL\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_sarch_ts ON short_archive(ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_sarch_talker ON short_archive(talker, ts DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_sarch_arch ON short_archive(archived_at);\n"
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_sarch ON short_archive(ts, talker, role, content);\n",
    ),
    (
        12,
        # 三级分层（2026-11-30，端 → 项目 → 会话）：短区项目标记正式进迁移。
        # 事由：proj 列和 short_proj_map 一直是手工 ALTER 建的，源码里没有；
        # 生产库靠手改活着，换新库/重建容器就丢，而且没人会发现——写进去的 proj
        # 会被静默丢弃（INSERT 语句里没这一列），白板就永远归不了项目。
        # 这里补成正式迁移，ALTER 的"列已存在"由 migrate() 的幂等分支吃掉。
        "ALTER TABLE short_talk ADD COLUMN proj TEXT;\n"
        "ALTER TABLE short_archive ADD COLUMN proj TEXT;\n"
        "CREATE TABLE IF NOT EXISTS short_proj_map (\n"
        "  session_id TEXT PRIMARY KEY,\n"
        "  proj TEXT NOT NULL DEFAULT '',\n"
        "  note TEXT NOT NULL DEFAULT '',\n"
        "  updated_at TEXT NOT NULL\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_spm_proj ON short_proj_map(proj);\n",
    ),

    (
        14,
        # T-429 P0-2：第二套词法索引 fts2（jieba 分词 + unicode61 + bm25）。
        # 单独一个迁移：v1 只在空库时跑，改 SCHEMA_V1 对现有库等于没改。
        # 表里存"切好词再空格拼回去"的文本，查一个词就是查一个 token。
        # 回滚：policy.fts.engine 改回 trigram，表和双写留着不碍事。
        "CREATE VIRTUAL TABLE IF NOT EXISTS fts2 USING fts5(\n"
        "    title, qs, body, tokenize = 'unicode61'\n"
        ");\n",
    ),

    (
        15,
        # S21g（2026-12-11）：recall_trace 记下当次的 confidence 判档。
        # 为什么：3.30 那条"低分就返回空"的口径要落地，得先能验收"上层有没有听"。
        # 可 trace 里只有 item_ids —— 事后看不出这一次我们到底说了"很可能没有"
        # 还是"能答"，也就无法统计上层在 level2 时硬答了几次。
        # 只加两列，只在 INSERT 时填，不动任何既有读写路径。
        "ALTER TABLE recall_trace ADD COLUMN conf_level INTEGER;\n"
        "ALTER TABLE recall_trace ADD COLUMN conf_sim REAL;\n",
    ),

    (
        16,
        # 2026-12-11（五短板 P1）：给"压缩丢细节"和"抽取不可溯源"补三样东西。
        # 只加列、只建空表，不动任何既有行，不动任何既有读写路径。
        #
        # memory.source_ids：这条 distill 记忆来自哪些原始 episode/turn（JSON 数组）。
        #   没有它，压缩后无法回溯原话，也就无法解释"为什么记成这样"。
        # memory.quote：≤200 字原文片段。**不许再压缩**，是细节题（数字/例外/否定）的
        #   最后一道保险。只可通过 source_ids 回读，不单独进向量索引，避免变成第二套记忆。
        # memory.ctx_prefix：doc_chunk 索引时前置的上下文（文档 > 章节 > 上一句）。
        #   检索侧零开销，重嵌时直接拼进被索引文本。
        #
        # episode：无损原始层，只追加、不压缩、不进向量、不设 TTL。
        #   short_talk 有 expire_at，会被清；不能当原文层用。
        #
        # extract_candidate：抽取影子表。两段式抽取的产物先落这里，
        #   人工看够精度再 promote 进 memory。写满 3 天没人看也不会污染主库。
        "ALTER TABLE memory ADD COLUMN source_ids TEXT NOT NULL DEFAULT '[]';\n"
        "ALTER TABLE memory ADD COLUMN quote TEXT NOT NULL DEFAULT '';\n"
        "ALTER TABLE memory ADD COLUMN ctx_prefix TEXT NOT NULL DEFAULT '';\n"
        "CREATE TABLE IF NOT EXISTS episode (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  scope TEXT NOT NULL DEFAULT 'default',\n"
        "  session_id TEXT NOT NULL DEFAULT '',\n"
        "  client TEXT NOT NULL DEFAULT '',\n"
        "  role TEXT NOT NULL DEFAULT '',\n"
        "  content TEXT NOT NULL,\n"
        "  occurred_at TEXT NOT NULL,\n"
        "  created_at TEXT NOT NULL,\n"
        "  meta TEXT NOT NULL DEFAULT '{}'\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_episode_session ON episode(session_id, occurred_at);\n"
        "CREATE INDEX IF NOT EXISTS idx_episode_created ON episode(created_at DESC);\n"
        "CREATE TABLE IF NOT EXISTS extract_candidate (\n"
        "  id TEXT PRIMARY KEY,\n"
        "  session_id TEXT NOT NULL DEFAULT '',\n"
        "  scope TEXT NOT NULL DEFAULT 'default',\n"
        "  client TEXT NOT NULL DEFAULT '',\n"
        "  text TEXT NOT NULL,\n"
        "  kind TEXT NOT NULL DEFAULT 'fact',\n"
        "  confidence REAL NOT NULL DEFAULT 0.5,\n"
        "  source_ids TEXT NOT NULL DEFAULT '[]',\n"
        "  quote TEXT NOT NULL DEFAULT '',\n"
        "  status TEXT NOT NULL DEFAULT 'pending',\n"
        "  action TEXT NOT NULL DEFAULT '',\n"
        "  gate_json TEXT NOT NULL DEFAULT '{}',\n"
        "  similar_ids TEXT NOT NULL DEFAULT '[]',\n"
        "  created_at TEXT NOT NULL,\n"
        "  decided_at TEXT\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_ec_status ON extract_candidate(status, created_at DESC);\n"
        "CREATE INDEX IF NOT EXISTS idx_ec_session ON extract_candidate(session_id);\n",
    ),

    (
        21,
        # 2026-12-13（0.6.61）：把「记忆自己声明的问法」从 fts 的 questions 列里单独立一张表。
        # 为什么要单立：questions 列是给 FTS5 trigram 用的，查的时候先 jieba 切词、再拼短语，
        # 问「我身体有什么毛病」实际发出去的是 `"身体什么"`——索引里存着原句，查询却从不用原句去对。
        # 这张表存的就是原句，让 alias 通道能拿「问句 vs 问法」直接比字面，绕开切词。
        #
        # 只存短语、不存正文；一条记忆可以有多行（问法里用「、」分开的每一段）。
        # 派生数据，可从 memory.content 全文重建（scripts/reindex_questions.py 会一起刷）。
        "CREATE TABLE IF NOT EXISTS mem_alias (\n"
        "  mid TEXT NOT NULL,\n"
        "  phrase TEXT NOT NULL,\n"
        "  PRIMARY KEY (mid, phrase)\n"
        ");\n"
        "CREATE INDEX IF NOT EXISTS idx_mem_alias_mid ON mem_alias(mid);\n",
    ),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_POLICY_NO_LITERAL = object()


def _policy_text(value: Any) -> str:
    """policy 值落库前的序列化。

    2026-12-03 修双层编码。PUT /v1/policy 的 value 走查询参数（FastAPI 把
    Any 当 query 处理），到手永远是字符串。原来无条件 json.dumps，
    传 '{"a":1}' 会存成 '"{\\"a\\":1}"'，读一次 json.loads 仍是字符串，
    store.search 的 src_w.get(...) 直接 AttributeError，检索整体 500。

    现在的规则：
    - 字符串且形似 JSON 容器（{ 或 [ 开头）→ 解析后规范化回文本，只存一层；
    - 字符串本身就是合法标量字面量（"1.0"/"true"/"30"/"null"）→ 原样落库，
      读取时还原成 float/bool/int，不再套一层引号；
    - 其它字符串、数字、布尔 → 照旧 dumps（"decay" 存成 '"decay"'，读取时还原）。

    2026-12-04 补标量分支：HTTP PUT 的 value 永远是字符串，写数字会存成
    '"1.0"'，db.policy() 单次 loads 得到字符串，全靠 store.py 里三十处
    float()/int()/_truthy() 兜着才没炸。兜住了是运气，不是设计，所以在这里收口。
    """
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in "{[":
            try:
                obj = json.loads(s)
            except Exception:
                obj = None
            if isinstance(obj, (dict, list)):
                return json.dumps(obj, ensure_ascii=False)
        else:
            try:
                lit = json.loads(s)
            except Exception:
                lit = _POLICY_NO_LITERAL
            if lit is not _POLICY_NO_LITERAL and not isinstance(lit, (dict, list)):
                # 只认「原串就是该标量的 JSON 字面量」这一种，避免把 "1 2" 之类误转
                if json.dumps(lit, ensure_ascii=False) == s:
                    return s
    return json.dumps(value, ensure_ascii=False)


# 2026-12-04（#88）：写入路径版本化。
# 531 条 active 条 revision>1 而 valid_to 为空，旧正文已被原地覆盖、不可回看，
# oplog 又不存正文，无法重建。从今起每次覆盖前把旧版本存进 memory_history。
MIGRATIONS.append((13, 'CREATE TABLE IF NOT EXISTS memory_history ( id INTEGER PRIMARY KEY AUTOINCREMENT, mid TEXT NOT NULL, revision INTEGER, title TEXT, content TEXT, tags TEXT, meta TEXT, state TEXT, scope TEXT, kind TEXT, importance REAL, valid_from TEXT, valid_to TEXT, superseded_by TEXT, archived_at TEXT NOT NULL, reason TEXT);\nCREATE INDEX IF NOT EXISTS idx_mh_mid ON memory_history(mid, revision DESC);\nCREATE INDEX IF NOT EXISTS idx_mh_ts ON memory_history(archived_at DESC)'))


# 2026-12-11：抽取断点续抽。分窗抽取能把覆盖率从 5.8% 抬到 100%，但代价是
# 一场 62 轮会话 258 秒（≈4.2s/轮），455 条会话全量重抽不现实。记一个水位：
# 每条会话已经抽到第几轮，夜间任务下次只抽新增的那一段。
# 编号从 17 起：14 已被 fts2 占用，写 14 会被 `if ver <= version: continue` 静默跳过
# （实测副本库版本 16，表根本没建出来）。
MIGRATIONS.append((17, 'CREATE TABLE IF NOT EXISTS extract_cursor (\n  session_id TEXT PRIMARY KEY,\n  rows_done INTEGER NOT NULL DEFAULT 0,\n  updated_at TEXT NOT NULL DEFAULT \'\',\n  note TEXT NOT NULL DEFAULT \'\'\n);\nCREATE INDEX IF NOT EXISTS idx_ecur_ts ON extract_cursor(updated_at DESC)'))

# 上面的常量在 MIGRATIONS 定义处就算好了（16），追加块在它之后 → 必须重算，否则
# SCHEMA_VERSION 永远报 16、/health 里看不出新迁移。
SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)

# 2026-12-12：抽取侧一直缺"落库"这一步 —— extract_candidate 里堆着 ADD，注释写着
# "人工看过精度才允许 promote"，但代码里根本没有 promote。补一列存晋升后的记忆 id，
# 人工/夜间晋升都能事后追溯（哪条候选变成了哪条记忆）。
MIGRATIONS.append((18, "ALTER TABLE extract_candidate ADD COLUMN promoted_id TEXT NOT NULL DEFAULT '';\n"
                       "CREATE INDEX IF NOT EXISTS idx_ec_promoted ON extract_candidate(promoted_id)"))
SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)

# 2026-12-12（第31层）：白板写入即入队。
# 病灶：抽取只在夜里 04:30 跑一次，今天下午说的话要等到明天凌晨才可能进库；
# 这期间下一条会话问起这件事，库里根本没有——用户感受就是"刚说过，它又不知道"。
# 修法不是把夜跑改成每分钟（模型调用会爆，且半句就抽质量差），而是：
# 写白板时只做一次毫秒级 upsert，把这个会话挂进 extract_queue；
# 消费交给独立线程，等这个会话静默 45 秒（这段话说完）再按水位增量抽。
MIGRATIONS.append((19, 'CREATE TABLE IF NOT EXISTS extract_queue (\n'
                       "  session_id TEXT PRIMARY KEY,\n"
                       "  client TEXT NOT NULL DEFAULT '',\n"
                       "  first_at TEXT NOT NULL DEFAULT '',\n"
                       "  last_at TEXT NOT NULL DEFAULT '',\n"
                       "  rows_hint INTEGER NOT NULL DEFAULT 0,\n"
                       "  tries INTEGER NOT NULL DEFAULT 0,\n"
                       "  note TEXT NOT NULL DEFAULT ''\n"
                       ');\n'
                       'CREATE INDEX IF NOT EXISTS idx_eq_last ON extract_queue(last_at)'))
SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)

# 2026-12-12（第 49 层）：recall_trace 记下"这次是哪些通道把条目送上来的"。
# 病灶：11 路检索通道谁在真贡献，此前只能看单次响应里的 trace 字段（不落库）。
# 于是"某个通道一直开着但从不产出"这件事无法用数据回答，只能靠一次改一个值去试。
# 口径：只记最终交出去的那 k 条 —— 每条按它的首命中通道计数，另记每通道候选条数。
#   形如 {"vector":{"n":100,"top":7,"best":1},"fts":{"n":20,"top":2,"best":3}}
#   n=候选条数、top=进入最终结果条数、best=最好名次（1 最好）
# 只加一列、只在 INSERT 时填，不动任何既有读写路径；旧行留 NULL 照样能读。
MIGRATIONS.append((20, "ALTER TABLE recall_trace ADD COLUMN chan TEXT;"))
SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)


class Database:
    """单连接 + 可重入锁。WAL 下读多写少场景足够；避免多线程连接池带来的锁竞争。

    2026-11-24 加固：单连接意味着**任何一条写语句都会隐式开启事务并持有写锁，
    直到 commit**。只要有一条路径漏提交（异常、早返回、后台线程），这个连接就会
    长期把 WAL 写锁握在手里 —— 表现是库自身读写正常，但**外部进程（脚本 / 另一个
    Agent）连上来写入时一律 `database is locked`**，连 30 秒 busy_timeout 都等不到。
    当天实测复现过一次持续 40 分钟的锁死（CPU 0.26%、WAL 停涨）。

    因此这里加三层防线：
    1. `txn()` 显式事务上下文，新写路径一律用它（异常必回滚）；
    2. 写语句环形缓冲，泄漏时能打印"最近写了什么"；
    3. 看门狗线程：事务存活超阈值就告警并强制提交，超硬阈值直接回滚 —— 宁可牺牲
       单次批量写入的原子性，也不让一把锁把整个库对外变成只读。
    """

    #: 事务存活超过这个秒数就告警 + 强制提交
    TXN_SOFT_LIMIT = 15.0
    #: 超过这个秒数仍存活则直接回滚（几乎一定是漏提交了）
    TXN_HARD_LIMIT = 90.0

    def __init__(self, path: Path, embed_dim: int = 512):
        self.path = Path(path)
        self.embed_dim = embed_dim
        self.lock = threading.RLock()
        self._vec_ready = False
        # 2026-12-11（T4）：vec0 表里写死的维度。跟 self.embed_dim 不一致时，
        # 每条 vec_upsert 都会失败，而失败只进日志 —— 服务照样 /health ok=True、
        # 只是向量通道悄悄变成 0 条。这里把"实际维度"记下来，让上层能报出来。
        self.vec_dim_actual = 0
        self.vec_dim_mismatch = False
        self.vec_skipped = 0
        self.vec_backend: str = "numpy"
        # W3-2026-12-05：线程本地只读连接（见 _ro_conn）。
        # 默认开；MNEMO_RO_READS=0 可一键关掉回旧行为。
        self._local = threading.local()
        self._ro_hit = 0
        self._ro_fb = 0
        self._ro_logged = 0
        self._ro_enabled = str(os.getenv("MNEMO_RO_READS", "1") or "1").strip().lower() not in ("0", "false", "off")
        self._conn = self._connect()
        self._write_log: collections.deque = collections.deque(maxlen=24)
        self._txn_since: float | None = None
        self._closed = False
        self.migrate()
        self._start_watchdog()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    # W3-2026-12-05：线程本地只读连接。
    # 为什么：主连接只有一条、配一把全局 RLock，所有读都在排队。实测 /v1/search
    # 并发 1/4/8 时 P50 = 562/2056/4473ms、吞吐恒定 1.7~1.9 次/秒 —— 全是排队时间。
    # WAL 本来就允许多读并发，这里给每个线程一条 mode=ro 连接，读不再抢那把锁；
    # 写仍然只有主连接一条，写路径完全不变。
    def _ro_conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "ro", None)
        if c is None:
            c = sqlite3.connect("file:%s?mode=ro" % self.path.as_posix(),
                                uri=True, timeout=30.0, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA query_only=ON")
            c.execute("PRAGMA cache_size=-8192")
            c.execute("PRAGMA mmap_size=268435456")
            # W3-2026-12-05：只读连接也要装 sqlite_vec，否则 vec_distance_* 一律
            # 抛 "no such function" 回退主连接，向量通道被全局锁死死串行 —— 这正是
            # 并发 8 吞吐只有 1.2 次/秒的元凶。扩展本身只读，不会写库。
            try:
                import sqlite_vec  # type: ignore
                c.enable_load_extension(True)
                sqlite_vec.load(c)
                c.enable_load_extension(False)
            except Exception:
                pass
            self._local.ro = c
        return c

    def _ro_maybe_log(self) -> None:
        n = self._ro_hit + self._ro_fb
        if n - self._ro_logged >= 500:
            self._ro_logged = n
            try:
                import logging
                logging.getLogger(__name__).info(
                    "ro reads: hit=%d fallback=%d (%.1f%% hit)",
                    self._ro_hit, self._ro_fb,
                    100.0 * self._ro_hit / max(1, n))
            except Exception:
                pass

    def _read_via_ro(self, sql: str, params: tuple) -> list[sqlite3.Row] | None:
        """能走只读连接就走，走不了返回 None 交给主连接。

        只在主连接当前没有未提交事务时才走：否则会读不到自己刚写还没提交的行。
        """
        if not self._ro_enabled:
            return None
        try:
            if self._conn.in_transaction:
                self._ro_fb += 1
                self._ro_maybe_log()
                return None
            rows = self._ro_conn().execute(sql, params).fetchall()
            self._ro_hit += 1
            self._ro_maybe_log()
            return rows
        except sqlite3.Error as exc:
            self._ro_fb += 1
            if self._ro_fb <= 3:
                log_safe = " ".join(str(exc).split())[:120]
                try:
                    import logging
                    logging.getLogger(__name__).warning("ro fallback: %s | %s", log_safe, sql[:80])
                except Exception:
                    pass
            self._ro_maybe_log()
            return None

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA temp_store=MEMORY")
        # perf-20261127：读多写少，热页留内存、映射库文件，省掉重复页 IO
        conn.execute("PRAGMA cache_size=-65536")     # 64MB 页缓存
        conn.execute("PRAGMA mmap_size=268435456")   # 256MB mmap
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ------------------------------------------------------------------ 迁移
    def migrate(self) -> None:
        with self.lock:
            cur = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            version = 0
            if cur:
                row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                version = int(row["value"]) if row else 0
            for ver, sql in MIGRATIONS:
                if ver <= version:
                    continue
                log.info("applying migration v%s", ver)
                for stmt in [s for s in sql.split(";\n") if s.strip()]:
                    try:
                        self.conn.execute(stmt)
                    except sqlite3.OperationalError as exc:  # 已存在等幂等错误
                        msg = str(exc)
                        if "already exists" not in msg and "duplicate column" not in msg:
                            raise
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(ver),),
                )
                self.conn.execute(
                    "INSERT INTO oplog(ts, actor, op, target, detail) VALUES(?,?,?,?,?)",
                    (now_iso(), "system", "migrate", str(ver), json.dumps({"version": ver})),
                )
                self.conn.commit()
        self._init_vector()

    # ------------------------------------------------------------------ 向量
    def _init_vector(self) -> None:
        try:
            import sqlite_vec  # type: ignore

            self.conn.enable_load_extension(True)
            sqlite_vec.load(self.conn)
            self.conn.enable_load_extension(False)
            version = None
            try:
                version = self.conn.execute("select vec_version()").fetchone()[0]
            except Exception:
                pass
            # 【名字对照】vec_index 是 sqlite-vec 的**热索引**，不是数据本身：
            # 真源是 memory.embedding（BLOB 列）。删了这张表数据一点不少，只是检索变慢，
            # 用 vec_reset 可从 embedding 重建。同名不同义的完整对照见 docs/naming-map.md。
            # 2026-12-13（0.6.14）：原名 vec_memory，"memory"这个词让人以为它就是记忆；
            # 其实它只是"记忆上的一层索引"。改名 vec_index，老库启动时自动迁移。
            self._migrate_vec_table()
            self.conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS vec_index USING vec0("
                "memory_id TEXT PRIMARY KEY, embedding float[%d])" % (self.embed_dim,)
            )
            self.conn.commit()
            # 2026-12-11（T4）：IF NOT EXISTS 意味着"表已存在但维度不同"时它是**静默成功**的，
            # 之后每条 vec_upsert 都撞维度错、只写日志。这里读回表定义里的真实维度，
            # 对不上就记下来（不自动删表：删表要清 embedding，属换模型才该做的事，
            # 由 modelops 的 vec_reset 显式触发）。
            try:
                row = self.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='vec_index'").fetchone()
                m = re.search(r"float\[(\d+)\]", (row[0] if row else "") or "")
                self.vec_dim_actual = int(m.group(1)) if m else int(self.embed_dim)
            except Exception:
                self.vec_dim_actual = int(self.embed_dim)
            self.vec_dim_mismatch = bool(self.vec_dim_actual) and self.vec_dim_actual != int(self.embed_dim)
            if self.vec_dim_mismatch:
                log.error("vec0 维度不一致：表里是 float[%d]，当前模型是 %d 维。"
                          "向量写入会全部失败（检索退化为字面通道）。"
                          "换模型请走 modelops 的 vec_reset(%d) 再 backfill。",
                          self.vec_dim_actual, self.embed_dim, self.embed_dim)
            self._vec_ready = True
            self.vec_backend = "sqlite-vec"
            log.info("vector backend = sqlite-vec (%s)", version)
        except Exception as exc:  # 扩展缺失/语法不兼容都优雅退化
            log.warning("sqlite-vec unavailable (%s); fallback to numpy exact kNN", exc)
            self._vec_ready = False
            self.vec_backend = "numpy"

    def _migrate_vec_table(self) -> None:
        """0.6.14：vec_memory -> vec_index，老库启动时一次性迁移。

        为什么不用 RENAME：sqlite-vec 的 vec0 是虚表，`ALTER TABLE ... RENAME` 不保证可用，
        且它带一整套 shadow 表（`vec_memory_rowids` 等），改一个名字要跟着改一串。
        所以走"建新名 → 从真源回填 → 删旧名"，真源就是 memory.embedding，回填不丢数据。

        幂等：没有 vec_memory 就直接返回；两个名字都在（迁移中断）就把旧的删掉，不留两本账。
        失败不阻断启动：异常一律吞掉并 warning，旧名还能用，下次启动再迁。
        """
        try:
            names = {r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        except Exception as exc:
            log.warning("0.6.14 迁移跳过（读表名失败）：%s", exc)
            return
        if "vec_memory" not in names:
            return
        if "vec_index" in names:
            try:
                self.conn.execute("DROP TABLE IF EXISTS vec_index")
                self.conn.commit()
                log.info("0.6.14: vec_index 已在，删掉遗留的 vec_memory")
            except Exception as exc:
                log.warning("0.6.14 删遗留 vec_memory 失败：%s", exc)
            return
        try:
            # 维度沿用旧表定义，避免旧向量（比如换过模型留下的 768 维）塞不进新表
            old_dim = int(self.embed_dim)
            row = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='vec_memory'").fetchone()
            m = re.search(r"float\[(\d+)\]", (row[0] if row else "") or "")
            if m:
                old_dim = int(m.group(1))
            old_rows = int(self.conn.execute(
                "SELECT count(*) FROM vec_memory").fetchone()[0])
            self.conn.execute(
                "CREATE VIRTUAL TABLE vec_index USING vec0("
                "memory_id TEXT PRIMARY KEY, embedding float[%d])" % old_dim)
            # 逐行搬：vec0 对 INSERT...SELECT 的兼容性不稳（0.6.14 首版就吃了这个亏），
            # 逐行插即使某行失败也只丢那一行，其余照搬。
            moved = 0
            try:
                old = self.conn.execute(
                    "SELECT memory_id, embedding FROM vec_memory").fetchall()
            except Exception as exc:
                log.warning("0.6.14 读旧表失败：%s", exc)
                old = []
            for r in old:
                try:
                    self.conn.execute(
                        "INSERT INTO vec_index(memory_id, embedding) VALUES(?, ?)",
                        (r["memory_id"], r["embedding"]))
                    moved += 1
                except Exception:
                    pass
            self.conn.execute("DROP TABLE IF EXISTS vec_memory")
            self.conn.commit()
            log.info("0.6.14: vec_memory -> vec_index 迁移完成（旧 %d 行，搬入 %d 行，%d 维）",
                     old_rows, moved, old_dim)
            if old_rows and moved < old_rows:
                log.warning("0.6.14: 搬入 %d 行少于旧表 %d 行（可跑 vec_rebuild 从 embedding 补齐）",
                            moved, old_rows)
            try:
                self.conn.execute(
                    "INSERT INTO oplog(ts, actor, op, target, detail) VALUES(?,?,?,?,?)",
                    (now_iso(), "system", "migrate", "vec_index",
                     json.dumps({"from": "vec_memory", "old_rows": old_rows,
                                 "moved": moved, "dim": old_dim})),
                )
                self.conn.commit()
            except Exception:
                pass
        except Exception as exc:
            log.warning("0.6.14: vec_memory -> vec_index 迁移失败（旧名继续可用）：%s", exc)

    def _init_large_col(self) -> None:
        """【已停用】大模型第二路向量（2026-11-27 加，2026-12-13 清）。

        留着这个方法只为讲清楚发生过什么：原来这里 `ALTER TABLE` 给 memory 加一列
        `embedding_large`（1024 维，569 条历史数据，2.2 MB），供大模型对候选重排。
        实测零调用——`MNEMO_LARGE` 从来没开过，权重也一直是默认，重排段从未执行。
        0.6.50 把列和重排段一起清掉：本方法不再调用，`memory` 表也不再建这列。
        老库若还留着这列，不影响读写（查询按 PRAGMA 取列名，会自动跳过）。
        """
        return

    @property
    def vec_ready(self) -> bool:
        return self._vec_ready

    def vec_upsert(self, memory_id: str, blob: bytes | None) -> None:
        if not self._vec_ready or blob is None:
            return
        if self.vec_dim_mismatch:
            # 维度不一致时逐条报错会刷满日志、还把真实原因埋在 300 行 warning 里。
            # 这里只数数、每 200 条提示一次，并把总数留给 stats。
            self.vec_skipped += 1
            if self.vec_skipped == 1 or self.vec_skipped % 200 == 0:
                log.error("向量写入被跳过（vec0 float[%d] vs 模型 %d 维），已跳过 %d 条；"
                          "换模型请先 vec_reset(%d) 再 backfill",
                          self.vec_dim_actual, self.embed_dim, self.vec_skipped, self.embed_dim)
            return
        import struct

        vec = list(struct.unpack("<%df" % (len(blob) // 4), blob))
        # 2026-11-24 修：这里原来不提交。最坏的情况是 DELETE 成功、INSERT 失败被
        # except 吞掉 —— 索引丢了、事务还开着，正是“锁死但 CPU 不动”的成因之一。
        # 现在失败一起回滚，成功自己提交。
        del_sql = "DELETE FROM vec_index WHERE memory_id = ?"
        ins_sql = "INSERT INTO vec_index(memory_id, embedding) VALUES(?, ?)"
        try:
            with self._settle_scope("vec_upsert"):
                self._conn.execute(del_sql, (memory_id,))
                self._note_stmt(del_sql)
                self._conn.execute(ins_sql, (memory_id, json.dumps(vec)))
                self._note_stmt(ins_sql)
        except Exception as exc:
            log.warning("vec upsert failed for %s: %s", memory_id, exc)

    def vec_delete(self, memory_id: str) -> None:
        if not self._vec_ready:
            return
        del_sql = "DELETE FROM vec_index WHERE memory_id = ?"
        try:
            with self._settle_scope("vec_delete"):
                self._conn.execute(del_sql, (memory_id,))
                self._note_stmt(del_sql)
        except Exception:
            pass

    def vec_rebuild(self) -> int:
        """从 memory.embedding 真源重建向量索引。"""
        if not self._vec_ready:
            return 0
        with self.lock:
            self.conn.execute("DELETE FROM vec_index")
        n = 0
        rows = self.conn.execute(
            "SELECT id, embedding FROM memory WHERE embedding IS NOT NULL AND state != 'deleted'"
        ).fetchall()
        for row in rows:
            self.vec_upsert(row["id"], row["embedding"])
            n += 1
        with self.lock:
            self.conn.commit()
        log.info("vector index rebuilt: %s rows", n)
        return n

    def vec_reset(self, new_dim: int) -> int:
        """换向量模型时重建向量表，并把旧向量清空（返回清空的行数）。

        这是本库唯一会 DROP 索引表的操作，调用方必须是"换模型"这一条路径：
        vec0 的维度写在表定义里（float[512]），换 768/1024 维模型时
        ALTER 不了，只能删表重建；而 memory.embedding 里存的还是旧维度的
        浮点数，不一起清掉的话 backfill 会以为"这条已经用新模型编过了"，
        于是把 512 个浮点塞进 768 维的表 —— sqlite-vec 直接报维度错。
        """
        if not self._vec_ready:
            self.embed_dim = int(new_dim)
            return 0
        with self.lock:
            try:
                self.conn.execute("DROP TABLE IF EXISTS vec_index")
                self.conn.commit()
            except Exception as exc:
                log.warning("drop vec_index failed: %s", exc)
        self.embed_dim = int(new_dim)
        cleared = 0
        try:
            rows = self.conn.execute(
                "SELECT COUNT(*) FROM memory WHERE state != 'deleted' AND embedding IS NOT NULL"
            ).fetchone()
            cleared = int(rows[0]) if rows else 0
            with self.lock:
                self.conn.execute("UPDATE memory SET embedding = NULL, embed_model = NULL")
                self.conn.commit()
        except Exception as exc:
            log.warning("clear embeddings failed: %s", exc)
        self._init_vector()
        log.warning("vec0 重建：维度 %d，清空 %d 条旧向量", self.embed_dim, cleared)
        return cleared

    # ------------------------------------------------------------------ 基础
    # 2026-12-11（S16）：只读入口的写语句守卫。
    # 病根（PF-49）：`q()` 先走只读连接，写语句被只读连接接走 → 抛 readonly 错被吞 → 返回 None，
    # 调用方以为写成了，实际什么都没发生（S13 改 profile.source_id 就是这么静默失败的）。
    # 现在见到写语句直接炸，逼调用方改用 execute() + commit()。
    _WRITE_HEAD = ("insert", "update", "delete", "replace", "create", "drop", "alter", "vacuum")

    def _readonly_guard(self, sql: str) -> None:
        head = (sql or "").lstrip().split(None, 1)
        if head and head[0].lower() in self._WRITE_HEAD:
            raise ValueError("db.q()/q1() 是只读入口：写语句请用 db.execute() 或 db.conn.execute() + db.commit()"
                             "（PF-49：只读连接会把写语句接走并静默失败）| %s" % sql.strip()[:60])

    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        self._readonly_guard(sql)
        p = tuple(params)
        rows = self._read_via_ro(sql, p)
        if rows is not None:
            return rows
        with self.lock:
            return self.conn.execute(sql, p).fetchall()

    def q1(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        self._readonly_guard(sql)
        p = tuple(params)
        rows = self._read_via_ro(sql, p)
        if rows is not None:
            return rows[0] if rows else None
        with self.lock:
            return self.conn.execute(sql, p).fetchone()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self._conn.execute(sql, tuple(params))
            self._note_stmt(sql)
            return cur

    def commit(self) -> None:
        with self.lock:
            self._conn.commit()
            self._txn_since = None

    # ------------------------------------------------------------------ 事务收口
    def settle(self, reason: str = "") -> bool:
        """把残留事务收掉并记一条 warning。

        存在意义：sqlite3 隐式事务下，任何一条漏提交的写都会让这条连接长期握
        WAL 写锁，服务自身读写照常、外部进程却写不进来（2026-11-24 故障形态）。
        这里是最后一道网，调用点：每个 HTTP 请求结束、每个后台写线程结束。
        """
        with self.lock:
            if not self._conn.in_transaction:
                return False
            log.warning(
                "residual transaction settled (reason=%s, 最近写入: %s)",
                reason or "-", self._recent_writes(),
            )
            with contextlib.suppress(Exception):
                self._conn.commit()
            self._txn_since = None
            return True

    @contextlib.contextmanager
    def _settle_scope(self, tag: str):
        """独立写自收口：进入前连接是干净的，退出时就由我自己提交/回滚。

        如果进入前已经有别人的事务开着（同一条连接是共享的），就不插手，
        交给开事务的那位决定 —— 这时提交只会提前提交别人的半截活儿。
        """
        with self.lock:
            inherited = self._conn.in_transaction
        ok = False
        try:
            yield
            ok = True
        finally:
            if not inherited:
                with self.lock:
                    with contextlib.suppress(Exception):
                        if ok:
                            self._conn.commit()
                        else:
                            self._conn.rollback()
                    self._txn_since = None

    @contextlib.contextmanager
    def txn(self, mode: str = "IMMEDIATE"):
        """显式事务：块内多条写要么全成要么全回滚，异常路径不会把锁留在手上。

        用法：
            with db.txn() as conn:
                conn.execute(...)
                conn.execute(...)
        """
        with self.lock:
            started = self._conn.in_transaction
            if not started:
                self._conn.execute(f"BEGIN {mode}")
            try:
                yield self._conn
            except BaseException:
                if not started:
                    with contextlib.suppress(Exception):
                        self._conn.rollback()
                self._txn_since = None
                raise
            else:
                if not started:
                    self._conn.commit()
                self._txn_since = None

    # ------------------------------------------------------------------ 事务看门狗
    _READ_PREFIXES = ("SELECT", "WITH", "PRAGMA", "EXPLAIN")

    def _note_stmt(self, sql: str) -> None:
        """记录写语句并在事务开启时打点，供泄漏诊断。"""
        head = sql.lstrip().split(" ", 1)[0].upper() if sql.strip() else ""
        is_write = head not in self._READ_PREFIXES
        if is_write:
            self._write_log.append((time.time(), sql.strip().replace("\n", " ")[:90]))
        if self._conn.in_transaction and self._txn_since is None:
            self._txn_since = time.time()

    def _recent_writes(self, n: int = 6) -> str:
        items = list(self._write_log)[-n:]
        if not items:
            return "(none)"
        return " | ".join(f"{int(t) % 86400 // 60}m{int(t) % 60}s:{s[:60]}" for t, s in items)

    def _start_watchdog(self) -> None:
        def loop() -> None:
            while not self._closed:
                time.sleep(2.0)
                with self.lock:
                    if self._closed:
                        return
                    if not self._conn.in_transaction:
                        self._txn_since = None
                        continue
                    if self._txn_since is None:
                        self._txn_since = time.time()
                        continue
                    age = time.time() - self._txn_since
                    if age >= self.TXN_HARD_LIMIT:
                        log.error(
                            "transaction held %.0fs -> rolling back (写路径漏提交？最近写入: %s)",
                            age, self._recent_writes(),
                        )
                        self._txn_since = None
                        with contextlib.suppress(Exception):
                            self._conn.rollback()
                    elif age >= self.TXN_SOFT_LIMIT:
                        log.warning(
                            "transaction held %.0fs -> force commit（外部写入会被这把锁挡住，最近写入: %s）",
                            age, self._recent_writes(),
                        )
                        self._txn_since = None
                        with contextlib.suppress(Exception):
                            self._conn.commit()

        t = threading.Thread(target=loop, daemon=True, name="mnemo-txn-watchdog")
        t.start()
        self._watchdog = t

    def oplog(self, op: str, target: str = "", detail: dict | None = None, actor: str = "") -> None:
        sql = "INSERT INTO oplog(ts, actor, op, target, detail) VALUES(?,?,?,?,?)"
        # 2026-11-24 修：原来这里直接 conn.execute 且不提交、也不进 _write_log。
        # 后果①：只要有一次 oplog 是最后一句（例如 _bg_extract_profile 收尾），
        #        事务就永久挂在连接上，外部进程全部写不进；
        # 后果②：看门狗打印“最近写入”时看不到它，排障等于蒙眼。
        with self._settle_scope("oplog"):
            self._conn.execute(
                sql,
                (now_iso(), actor, op, target, json.dumps(detail or {}, ensure_ascii=False)),
            )
            self._note_stmt(sql)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.q1("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str, commit: bool = True) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            # 2026-12-10（S5-5）：commit=False 给批量灌库让路——批量路径是「N 条一个事务」，
            # 这里每条都提交会把批提交打回逐条提交（实测 20 条 3.5 条/秒，比不改还慢）。
            # 单条写入照旧提交，行为不变。
            if commit:
                self.conn.commit()

    def policy(self) -> dict[str, Any]:
        # 2026-12-14：加 3 秒内存缓存。实测一次检索里 policy() 被调两次，
        # 每次全表读 + 逐行最多剥三层 JSON，5 次检索合计 61 毫秒；配置项几分钟才改一次，
        # 3 秒滞后对调参没有实际影响，set_policy 里会主动作废。
        _pnow = time.time()
        _pc = getattr(self, "_policy_cache", None)
        if _pc is not None and _pnow - _pc[0] < 3.0:
            return dict(_pc[1])
        out: dict[str, Any] = {}
        for row in self.q("SELECT key, value FROM policy"):
            v: Any = row["value"]
            # 2026-12-03 修：历史脏数据可能是双层 JSON。PUT /v1/policy 的 value 走查询
            # 参数，到手永远是字符串，原来 set_policy 又无条件 json.dumps 一次，于是库里
            # 存成 '"{\"a\":1}"'。单次 load 出来还是字符串，store.search 里
            # src_w.get() 当场 AttributeError，整个检索 500（当天实盘踩到）。
            # 这里循环剥到不再是「JSON 字符串」为止，最多三层，防更早的脏数据。
            for _ in range(3):
                if not isinstance(v, str):
                    break
                try:
                    nv = json.loads(v)
                except Exception:
                    break
                if not isinstance(nv, (dict, list)):
                    # 数字/布尔这类标量：解析出来就用它（"5000" → 5000），不再往深处剥，
                    # 否则 "5000" 会一直当成可解析字符串反复处理。
                    v = nv
                    break
                v = nv
            out[row["key"]] = v
        self._policy_cache = (_pnow, out)
        return dict(out)

    def set_policy(self, key: str, value: Any, note: str = "") -> None:
        self._policy_cache = None          # 2026-12-14：改配置立刻作废缓存
        with self.lock:
            self.conn.execute(
                "INSERT INTO policy(key, value, updated_at, note) VALUES(?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, _policy_text(value), now_iso(), note),
            )
            # 2026-11-24 修：这里原来不提交，PUT /v1/policy 的调参只活在进程内存里，
            # 重启即回默认（实测 expand.weight 写入后 policy 表查不到）。
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self._closed = True
            with contextlib.suppress(Exception):
                self._conn.commit()
            self._conn.close()
