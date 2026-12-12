"""自动遗忘引擎。

判定策略（三层，全部可调，参数在 policy 表里）：

1) 保留度 R（连续衰减，决定排序与淘汰）
   参考 OBLIVION（arXiv 2604.00131）的交互式遗忘曲线，把"稳定度 S"拆成
   效用 U、频次 F、时距三项：
        R(t) = exp( -Δt / S )
        S   = (U + F + 0.5) × half_life × T
   其中 U = importance(0..1)，F = min(1, log1p(access)/3)，T 为温度（默认 1）。
   含义：越重要、越常被检索的记忆衰减越慢；写过一次再没人问的，R 掉得快。
   这就是"自动遗忘"的核心信号，而不是简单按天数删。

2) 生命周期分级（离散状态，决定可检索性）
    active  R ≥ cold_threshold(0.35)   —— 正常参与检索
    cold    0.12 ≤ R < 0.35            —— 可检索但排序打折
    archived R < 0.12                  —— 默认不参与检索，可显式取回
    deleted  R < 0.02 且距最后访问 > retention_days(180) —— 软删除，留墓碑
             （2026-12-10 起默认不走这一步：retention_purge=False 时只归档，真删要显式打开）
    hard purge 软删除超过 tombstone_days(90) —— 物理清理（先导出即可审计）

3) 不可遗忘豁免（比 Mnemon 的 importance≥4 / access≥3 更宽）
    pinned / importance ≥ 免疫门槛（policy: immunity_importance，现库 0.75）/ access_count ≥ 8 / (identity|rule 且 importance≥0.7)
    豁免对象不会进 archived 之后的层级，只在容量压力下降到 cold。

另有两个"隐性遗忘"（不删数据但降低存在感）：
    - 容量护栏：活跃条目超过 max_active 时按 R 从低到高降级，防库无限膨胀；
    - 替代抑制：被 supersedes 边标注的旧事实退出检索（保留历史可追溯），
      借用 Graphiti 的双时态设计。

遗忘模式（policy: forget.mode，2026-11-29）：
    decay   默认，即上述全部时间衰减行为；
    imp_cap 纯重要度+容量：时间衰减不驱动迁移，cold/archived 存量一律回 active，
            容量溢出（active 非免疫数 > max_active）按 importance 升序软删留墓碑。
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import data_root
from .db import now_iso
from .decay import decayed, half_life_for, half_life_map, later_iso

log = logging.getLogger("mnemo.forget")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def days_since(ts: str | None, now: datetime) -> float:
    dt = _parse(ts)
    if not dt:
        return 0.0
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def retention_score(
    row: dict[str, Any],
    now: datetime,
    half_life: float | None,
    temperature: float = 1.0,
    anchor: str | None = None,
) -> float:
    """单个条目的保留度 R。

    2026-11-27 改动（M1/M2）：不再「从 last_access_at 往回算满血」，
    改成「已存 R × 时间衰减」，锚点默认取 last_access_at / 上一轮 gc 时间。

    2026-11-29 修复：半衰期为 None 的类型（规程 rule、身份 identity）直接返回满分，
    不再走「已存 × 衰减」。原因是本算法读取的是已存 retention，一旦外部（清库脚本、
    手工改库）把某条的 retention 写成 0，之后乘任何衰减都还是 0，条目会永久卡在地板分，
    排序被压到底。实测 2026-11-29 发现【铁律·C 盘】【Magpie 运维】【mnemon 架构铁律】
    三条 importance=1.00 的铁律 retention 都是 0，就是这种情况。
    """
    if half_life is None:
        return 1.0
    # 2026-11-29：owner 区（主人本人的事）恒满分，不随时间打折。
    # 这里只挡"算分"，状态降级由 is_immune 挡。两道一起才算真护住。
    if str(row.get("scope") or "") == "owner":
        return 1.0
    return decayed(row, now, half_life, anchor=anchor, temperature=temperature)


def is_keep_archived(row: dict[str, Any]) -> bool:
    """人工归档标记：meta.keep_archived=True 的条目，gc 不得把它捞回 active。

    2026-12-01：imp_cap 模式原来写死"cold/archived 存量一律回 active"，意图是把
    历史上按时间/分数自动归档的存量捞回来。但它没区分人工归档——实测干跑一次
    recovered=57，正是当天人工清理掉的那批 11-23 回灌原话。也就是说**人工归档
    在这个机制下等于无效**：清理完，第二天 gc 一跑全回来。

    现在认 meta 里的显式标记，人工归档走 store.archive() 会自动打上。
    meta 解析失败一律按"非人工归档"处理（保守：宁可捞回来，也不让一条真被时间
    衰减掉的条目永久卡在 archived 里）。
    """
    raw = row.get("meta")
    if not raw:
        return False
    try:
        m = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return False
    return isinstance(m, dict) and m.get("keep_archived") is True


def is_keep_cold(row: dict[str, Any]) -> bool:
    """人工冷层标记：meta.keep_cold=True 的条目，gc 不得把它捞回 active。

    2026-12-13：病灶与 keep_archived 同源 —— imp_cap 模式写死"cold/archived 存量一律回
    active"，意图是把历史上按分数自动降级的存量捞回来。但它没区分**人工冷掉的**：
    运维脚本 `scripts/ops/freeze_cold.py` 把 1,109 条（一年多没被召回过的外部资料）
    转成 cold 之后，forgetting 每 30 分钟跑一次就把它们全部捞回 active。
    实测：19:02 转完（active 3,249 → 2,140），19:05 的下一轮 gc 就把 1,109 条原样写回
    （active 2,140 → 3,250），updated_at 正是 gc 那一秒。也就是说 `cold` 这个状态
    在 imp_cap 模式下**根本存不住**，人工冷层等于无效。

    判据沿用 keep_archived 的做法：认 meta 里的显式标记，由写入方负责打上。
    meta 解析失败一律按"非人工冷层"处理（保守：宁可让它照旧回 active，
    也不让一条真该回来的被永久卡在 cold 里）。
    """
    raw = row.get("meta")
    if not raw:
        return False
    try:
        m = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return False
    return isinstance(m, dict) and m.get("keep_cold") is True


def is_immune(
    row: dict[str, Any], *, importance_bar: float, access_bar: int, access_min_imp: float = 0.4
) -> bool:
    # 2026-11-29：owner 区（主人本人的事）无条件免疫。
    # 写死字面量而不是 import store 的常量，避免 forgetting <-> store 循环引用。
    if str(row.get("scope") or "") == "owner":
        return True
    if int(row.get("pinned") or 0) == 1:
        return True
    imp = float(row.get("importance") or 0)
    if imp >= importance_bar:
        return True
    if int(row.get("access_count") or 0) >= access_bar:
        # 2026-12-01（本轮）：注意 access_count 自 2026-11-30 起已经冻结。
        # 11-29 把检索读路径的 touch 默认关掉（P0：防搜索刷出假热度），
        # 而 recall 内部也显式 touch=False，全库没有任何调用方再传 touch=True。
        # 实测证据：11-30 创建的 84 条 access_count 全是 0、最大也是 0；
        # 11-27 及更早的条几乎全部 >=8（那是旧行为 + 评测留下的）。
        # 也就是说这条判据现在只对「历史老条」成立，新条永远跨不过来。
        # 保留它是因为老条的高次数确实代表真被反复用到，不该反过来把它们判成不免疫。
        # 但别再把 access_count 当作「当前热度」用，它是个快照，不是流量计。
        #
        # 2026-11-30：只对"原始流水入口"加重要度门槛，其他来源照旧免疫。
        #
        # 病灶：59 条 dsh-pc 抓下来的原话碎句（"还是磨砂玻璃啊""都是些什么啊 我习惯搜狗 微软"
        # "你来 以后每天都要弄"），imp 一律 0.2、长度 40~120 字，因为被检索命中 9 次
        # 就越过 immunity_access=8，从此免疫、永不衰减、容量淘汰也不碰 ——
        # 越碎越长寿，越长寿越被命中，是个自我强化的死循环。
        #
        # 为什么不能一刀切（试过，影响面 70 条，放弃了）：rule 里一大批 imp 0.4~0.6、
        # acc 30+ 的"教训"条（"排障铁律先看日志时间戳""测试桩写不全会把补丁误判成失败"）
        # 也会被一起打掉，还有 Q07 尺子的期望答案（rule / imp 0.2 / acc 32）。
        # 它们的 acc 高是因为真被反复用到，正是免疫要保的对象。
        # 所以只掐源头：原始对话流水（source=dsh-pc 或带 auto-capture 标）。
        _src = str(row.get("source") or "")
        _tags = str(row.get("tags") or "")
        if _src == "dsh-pc" or "auto-capture" in _tags:
            return imp >= access_min_imp
        return True
    if str(row.get("kind")) in ("identity", "rule") and imp >= 0.7:
        return True
    return False


class ForgettingEngine:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.s = store.s

    def run(self, apply: bool = True) -> dict[str, Any]:
        t0 = time.time()
        policy = self.db.policy()
        half_life = float(policy.get("half_life_days", self.s.half_life_days))
        # M2：半衰期按类型查表；M1：R 从"已存值"继续衰减，锚点要考虑上一轮 gc 的写入时刻
        hl_map = half_life_map(policy)
        prev_gc = self.db.get_meta("last_gc_at")
        cold_th = float(policy.get("cold_threshold", self.s.cold_threshold))
        arch_th = float(policy.get("archive_threshold", self.s.archive_threshold))
        purge_th = float(policy.get("purge_threshold", self.s.purge_threshold))
        retention_days = int(policy.get("retention_days", self.s.retention_days))
        # 2026-12-10：默认不自动真删，到点只归档（见 config.retention_purge 的注释）。
        retention_purge = bool(policy.get("retention_purge", self.s.retention_purge))
        tombstone_days = int(policy.get("tombstone_days", self.s.tombstone_days))
        max_active = int(policy.get("max_active", self.s.max_active))
        evict_batch = max(1, int(policy.get("evict_batch", 500)))
        imp_bar = float(policy.get("immunity_importance", self.s.immunity_importance))
        acc_bar = int(policy.get("immunity_access", self.s.immunity_access))
        acc_min_imp = float(policy.get("immunity_access_min_imp", 0.4))
        mode = str(policy.get("forget.mode", "decay"))   # 'decay'(现状) | 'imp_cap'(2026-11-29)
        if mode not in ("decay", "imp_cap"):
            mode = "decay"

        now = datetime.now(timezone.utc)
        rows = self.db.q(
            "SELECT id, kind, scope, importance, access_count, pinned, state, retention, created_at, updated_at, "
            "last_access_at, deleted_at, meta FROM memory WHERE state!='deleted'"
        )

        retain: dict[str, float] = {}
        state_map: dict[str, str] = {}
        orig: dict[str, str] = {}
        immune: dict[str, bool] = {}
        rows_by_id: dict[str, dict[str, Any]] = {}

        for r in rows:
            d = dict(r)
            mid = d["id"]
            rows_by_id[mid] = d
            orig[mid] = d["state"]
            hl = half_life_for(d.get("kind"), hl_map, half_life)
            anchor = later_iso(d.get("last_access_at"), prev_gc)
            r_val = retention_score(d, now, hl, anchor=anchor)
            retain[mid] = r_val
            immune[mid] = is_immune(d, importance_bar=imp_bar, access_bar=acc_bar, access_min_imp=acc_min_imp)
            st = d["state"]
            if mode == "imp_cap":
                # 遗忘=纯重要度+容量（主人 2026-11-29）：时间衰减不驱动迁移。
                # cold/archived 存量回 active；superseded 保持不动（替代抑制不变）。
                # 2026-12-01：人工归档（meta.keep_archived）不捞回。原逻辑一刀切，
                # 实测人工清掉的 57 条干跑时 recovered=57，等于清理成果白做。
                if (st in ("cold", "archived") and not is_keep_archived(d)
                        and not is_keep_cold(d)):
                    st = "active"
            else:
                if immune[mid]:
                    # 免疫条目只因容量压力降级，不因时间衰减进 cold/archived（否则 pinned 的记忆也会被打折排序）
                    # 2026-12-03：这里补上 keep_archived 判断。imp_cap 分支 12-01 就加过了，
                    # decay 分支一直漏着——从 imp_cap 切回 decay 时干跑实测 recovered=59，
                    # 全是人工归档掉的用户原话碎片（"怎么调用桌面版豆包的额度""路由决策模型还有别的推荐吗"）。
                    # 人工归档的意图不该因为换了个遗忘模式就被推翻。
                    if (st in ("cold", "archived") and not is_keep_archived(d)
                            and not is_keep_cold(d)
                            and not str(d.get("scope") or "").startswith("bench:")):
                        st = "active"
                elif st == "active" and r_val < cold_th:
                    st = "cold"
                elif st == "cold" and r_val >= cold_th:
                    # 2026-12-05（W1-#097）：评测域冷存不自动回灌。这批 bench 冷存是旧容量口径
                    # 误降的（W1-#096 已修口径），一 apply 就被捞回，评测语料 4324→5882，
                    # 98 题 cat1 实测掉 1 题。评测语料的状态属于标定资产，不让遗忘引擎左右。
                    # 2026-12-13：人工冷层（meta.keep_cold）同样不自动回灌，理由见 is_keep_cold。
                    if (not str(d.get("scope") or "").startswith("bench:")
                            and not is_keep_cold(d)):
                        st = "active"
                if st in ("active", "cold") and r_val < arch_th and not immune[mid]:
                    if (retention_purge and r_val < purge_th
                            and days_since(d["last_access_at"] or d["updated_at"], now) > retention_days):
                        st = "deleted"
                    else:
                        st = "archived"
            state_map[mid] = st

        # 容量护栏（只在活跃层做，避免把重要的也一起压掉）
        # 2026-11-29：免疫条目（含 owner 区）不参与容量降级，否则主人本人的事会被挤成 cold。
        capacity_demoted = 0
        capacity_deleted = 0
        # 2026-11-30：容量口径改成「全部活跃条」，不再只数非免疫的那些。
        # 原来只数非免疫 = 免疫条不占名额：免疫要是涨到 2 万，磁盘上早就超了，
        # 而触发器永远不响，容量线形同虚设。现在这个数字是真实的。
        #
        # 淘汰顺序分两段，免疫条永远排在后面：
        #   第一段 = 不免疫的（平时跟原来完全一样，先动这 129 条）
        #   第二段 = 免疫的（只有第一段清完还不够腾地方时才轮到）
        # 免疫的意思一直是"不因为时间过去、不因为没被问到而被清"，不是"磁盘满了也不清"。
        #
        # 两段内部同一套排序键，含两条护栏：
        # ① 规矩类（rule/procedure/identity）排最后再动 —— kind 写的就是"规矩"，
        #    不该因为没被问到、分数低就第一个被清走。实测候选池 129 条里混着 12 条
        #    低分规矩（"助手每天自己找书看一本"0.65、"三个 GitHub 仓库的去向"0.6），
        #    原本和 imp=0.2 的碎流水在同一个重要度梯队里排队。
        # ② 单轮最多删 evict_batch 条（默认 500）—— 某次批量导入 3000 条后，
        #    一次 gc 会连着软删几千条，来不及喊停。
        # 2026-12-05（W1-#096）：容量口径再收一次口 —— 评测域与外挂笔记不计入。
        # 病灶：bench（LoCoMo 4324 条 active）与 ext:edgeever（外挂笔记 8740 条）把
        # max_active=5000 顶穿，干跑 capacity_demoted=10505，且因为所有 active 的
        # retention 都在 0.98 上下、排序等于随机，一跑就把生产记忆随机砍掉一大片。
        # 这两类本来就不该和主人的记忆抢容量：bench 是评测数据，ext 是引用库，
        # 各自有自己的限流（bench 分域、NOTE_CAP）。
        _cap_exempt = ("bench:", "ext:")
        all_active = [
            m for m, st in state_map.items()
            if st == "active" and not str(rows_by_id[m].get("scope") or "").startswith(_cap_exempt)
        ]
        if len(all_active) > max_active:
            overflow = len(all_active) - max_active
            _protect = {"identity": 3, "rule": 2, "procedure": 2}

            def _cap_key(m: str) -> tuple:
                # 2026-12-01（本轮）：排序键里去掉了 access_count。
                # 它自 11-30 冻结（读路径不再 touch），老条手里握着 20~50 的大数、
                # 新条一律 0。留着它排序，一旦容量触发，**刚记的内容会排在前面先被删**，
                # 方向是反的。改成按 importance 然后 created_at 升序：同重要度里先淘汰老的，
                # 新写的至少能得到一次被用到的机会。
                # 注意这条只在 imp_cap 的容量淘汰里用，当前 active 697 / max_active 20000，
                # 实际不触发；这是修方向，不是改行为。
                return (
                    _protect.get(str(rows_by_id[m].get("kind") or ""), 0),
                    float(rows_by_id[m].get("importance") or 0),
                    str(rows_by_id[m].get("created_at") or ""),
                )

            if mode == "imp_cap":
                order = sorted([m for m in all_active if not immune.get(m)], key=_cap_key)
                order += sorted([m for m in all_active if immune.get(m)], key=_cap_key)
                victims = order[: min(overflow, evict_batch)]
                for mid in victims:
                    state_map[mid] = "deleted"
                    capacity_deleted += 1
            else:
                for mid in sorted(all_active, key=lambda m: retain[m])[:overflow]:
                    state_map[mid] = "cold"
                    capacity_demoted += 1

        counts = {"cold": 0, "archived": 0, "purged": 0, "recovered": 0}
        samples: list[dict[str, Any]] = []
        for mid, new_state in state_map.items():
            old = orig[mid]
            if new_state == old:
                continue
            if new_state == "cold":
                counts["cold"] += 1
            elif new_state == "archived":
                counts["archived"] += 1
            elif new_state == "deleted":
                counts["purged"] += 1
            elif new_state == "active":
                counts["recovered"] += 1
            if len(samples) < 10:
                samples.append({"id": mid, "retention": round(retain[mid], 4), "from": old, "to": new_state})
            if apply:
                if new_state == "deleted":
                    self.db.execute(
                        "UPDATE memory SET state='deleted', deleted_at=?, retention=?, updated_at=? WHERE id=?",
                        (now_iso(), retain[mid], now_iso(), mid),
                    )
                    self._drop_indexes(mid)
                else:
                    self.db.execute(
                        "UPDATE memory SET state=?, retention=?, updated_at=? WHERE id=?",
                        (new_state, retain[mid], now_iso(), mid),
                    )

        # 常态刷新 R，让检索立刻感知衰减（imp_cap 模式下只作展示，不参与遗忘判定）
        if apply:
            for mid, r_val in retain.items():
                if state_map.get(mid) == "deleted":
                    continue
                # 2026-12-05（W1-#097）：评测域的 retention 不改写。bench 检索一律 touch=False，
                # 没有真实的"被访问"语义，它的 retention 只是标定资产；实测改写一次，
                # 98 题 cat1 从 16/20 掉到 15/20，全量写回旧值立刻恢复。
                if str(rows_by_id[mid].get("scope") or "").startswith("bench:"):
                    continue
                self.db.execute("UPDATE memory SET retention=? WHERE id=?", (r_val, mid))

        # 索引一致性：清掉没有对应记忆的 FTS 行（手工删除/迁移中断会留下孤儿）
        # 2026-12-10（S21）：口径从「没有对应记忆」收紧为「对应的记忆不是活条目」。
        # 病根：软删除只改 state、`_drop_indexes` 之前的历史遗留没人回头清，实测
        # fts_content 11021 行里 7123 行指向墓碑（65%），检索每查一次白扫三分之二；
        # 清完 optimize 后 fts_data 28.4MB→12.4MB、整库 240MB→176MB。
        orphans = 0
        fts_ghost = 0
        vec_ghost = 0
        if apply:
            try:
                row = self.db.q1(
                    "SELECT count(*) AS c FROM fts_content f WHERE NOT EXISTS "
                    "(SELECT 1 FROM memory m WHERE m.rowid=f.id AND m.state!='deleted')")
                fts_ghost = int((row["c"] if row else 0) or 0)
                if fts_ghost:
                    orphans = self.db.execute(
                        "DELETE FROM fts WHERE rowid NOT IN "
                        "(SELECT rowid FROM memory WHERE state!='deleted')"
                    ).rowcount
                    # 删完不 optimize，段文件里的空洞不会回收，索引照样胖
                    self.db.execute("INSERT INTO fts(fts) VALUES('optimize')")
            except Exception as exc:
                log.info("fts ghost prune skipped: %s", exc)
            try:
                row = self.db.q1(
                    "SELECT count(*) AS c FROM vec_index_rowids v WHERE NOT EXISTS "
                    "(SELECT 1 FROM memory m WHERE m.id=v.id AND m.state!='deleted')")
                vec_ghost = int((row["c"] if row else 0) or 0)
                if vec_ghost and self.store.db.vec_ready:
                    self.store.db.vec_rebuild()
                    vec_ghost = 0
            except Exception as exc:
                log.info("vec ghost prune skipped: %s", exc)

        # 墓碑物理清理
        hard = 0
        for r in self.db.q("SELECT id, deleted_at FROM memory WHERE state='deleted'"):
            if days_since(r["deleted_at"], now) >= tombstone_days:
                hard += 1
                if apply:
                    self._drop_indexes(r["id"])
                    self.db.execute("DELETE FROM memory WHERE id=?", (r["id"],))

        trace_pruned = 0
        dead_edges = 0
        if apply:
            trace_pruned = self._prune_trace(now, policy)
            dead_edges = self._prune_dead_edges()
            self._prune_admin_logs(now, policy)
            self.store._vec_dirty = True
            # 2026-12-06（T-225）：扁平记录补 "scanned"。
            # 起因：调度器另写一条带 {"trigger","summary":{"scanned":N}} 的记录，
            # 而这条自己写的只有 cold/archived/... 没有 scanned，于是任何只读这条的人
            # （体检脚本、我自己）看到的"扫描 0 条"是缺省值不是实测值。
            self.db.oplog("gc", "", {**counts, "scanned": len(rows),
                                     "hard": hard, "capacity": capacity_demoted,
                                     "capacity_deleted": capacity_deleted, "mode": mode,
                                     "fts_orphans": orphans, "fts_ghost": fts_ghost,
                                     "vec_ghost": vec_ghost,
                                     "trace_pruned": trace_pruned, "dead_edges": dead_edges},
                          actor="system")
            self.db.set_meta("last_gc_at", now_iso())
            self.db.commit()

        result = {
            "applied": apply,
            "mode": mode,
            "summary": {
                "scanned": len(rows),
                "cold": counts["cold"],
                "archived": counts["archived"],
                "purged": counts["purged"],
                "recovered": counts["recovered"],
                "hard_purged": hard,
                "capacity_demoted": capacity_demoted,
                "capacity_deleted": capacity_deleted,
                "trace_pruned": trace_pruned,
                "dead_edges": dead_edges,
                "fts_ghost": fts_ghost,
                "vec_ghost": vec_ghost,
            },
            "samples": samples,
            "policy": {
                "forget_mode": mode,
                "half_life_days": half_life,
                "half_life_by_kind": hl_map,
                "anchor": "max(last_access_at, last_gc_at)",
                "cold_threshold": cold_th,
                "archive_threshold": arch_th,
                "purge_threshold": purge_th,
                "retention_days": retention_days,
                "tombstone_days": tombstone_days,
                "immunity_importance": imp_bar,
                "immunity_access": acc_bar,
            },
            "took_ms": int((time.time() - t0) * 1000),
        }
        log.info("gc done: %s", result["summary"])
        return result

    def _prune_admin_logs(self, now: datetime, policy: dict[str, Any]) -> int:
        return prune_admin_logs(self.db, policy, now)

    def _prune_trace(self, now: datetime, policy: dict[str, Any]) -> int:
        """清理过期的召回轨迹（2026-12-01）。

        轨迹只服务两件事：反馈回溯（看最近 50 条）和事后诊断。两件都用不到
        很久以前的行。但这张表原来只进不出 —— 2026-11-26 一天批量评测就灌进
        4671 行，按那个口径一年能到几十万行，而它从没有过清理。

        口径：超过 trace.keep_days 且没有人工裁决的行删掉。
        带了 verdict 的留着，那是判断"调权有没有依据"的唯一证据，不能随
        时间一起蒸发。

        2026-12-01 保留期 90 → 14 天：实测库里 3739 行、最早一行还在 90 天内，
        所以原逻辑一次都没删过，只涨不清是真的。轨迹的两种用途（反馈回溯看最近
        50 条、事后诊断看这几天）都用不到 14 天以前的行；store.py 里 feedback
        护栏校验也只看最近那次召回，窗口远小于 14 天。

        2026-12-01 追加行数上限：只改天数不管用。实测 3740 行最早才 5 天前，
        折合约 750 行/天，14 天窗口的稳态会到 1 万行 —— 比改之前还多。所以加
        一道硬上限 trace.keep_rows（默认 3000，同样只删无裁决的行），
        天数与行数谁先触发就按谁删。上限是"无论如何不超过"，天数管"旧的不留"。
        """
        try:
            keep_days = int(policy.get("trace.keep_days", 14) or 14)
        except Exception:
            keep_days = 14
        try:
            keep_rows = int(policy.get("trace.keep_rows", 3000) or 3000)
        except Exception:
            keep_rows = 3000
        if keep_days <= 0 and keep_rows <= 0:
            return 0
        cutoff = (now - timedelta(days=max(keep_days, 0))).strftime("%Y-%m-%dT%H:%M:%SZ")
        cnt = 0
        try:
            if keep_days > 0:
                row = self.db.q1(
                    "SELECT count(*) AS c FROM recall_trace "
                    "WHERE ts < ? AND (verdict IS NULL OR verdict='')",
                    (cutoff,),
                )
                n = int((row["c"] if row else 0) or 0)
                if n:
                    self.db.execute(
                        "DELETE FROM recall_trace "
                        "WHERE ts < ? AND (verdict IS NULL OR verdict='')",
                        (cutoff,),
                    )
                    log.info("trace pruned by age: %d rows older than %s", n, cutoff)
                    cnt += n
            if keep_rows > 0:
                # 超上限时从最老的开始删，同样只动没有裁决的行；
                # 有裁决的行是"调权有没有依据"的证据，宁可让它把上限顶破也不删。
                row = self.db.q1(
                    "SELECT count(*) AS c FROM recall_trace WHERE verdict IS NULL OR verdict=''"
                )
                free_n = int((row["c"] if row else 0) or 0)
                over = max(0, (self.db.q1("SELECT count(*) AS c FROM recall_trace")["c"] or 0) - keep_rows)
                if over and free_n:
                    rows = self.db.q(
                        "SELECT id FROM recall_trace WHERE verdict IS NULL OR verdict='' "
                        "ORDER BY ts ASC, id ASC LIMIT ?",
                        (min(over, free_n),),
                    ) or []
                    if rows:
                        self.db.execute(
                            "DELETE FROM recall_trace WHERE id IN (%s)"
                            % ",".join("?" * len(rows)),
                            [r["id"] for r in rows],
                        )
                        log.info("trace pruned by cap: %d rows over %d", len(rows), keep_rows)
                        cnt += len(rows)
            return cnt
        except Exception as exc:
            log.info("trace prune skipped: %s", exc)
            return 0

    def _prune_dead_edges(self) -> int:
        """作废「至少一端已经不是活条目」的边（2026-12-01）。

        边只在 `_link` 里新建，删/归档记忆时没有任何地方回头清边，所以
        「活条目连着死条目」的边只增不减。读取侧 2026-11-29 已经在 `_neighbors`
        里挡了一道（非 active 直接跳过），但那是挡祸不是治病：实测 3591 条有效边
        里 498 条一端已死（deleted 303 / archived 50 / superseded 156），每次联想
        都要白查一遍 memory 表再丢掉。

        口径：一端 state 不是 'active' 就置 invalidated_at。不看 relation、不给
        superseded 留例外 —— `_neighbors` 对非 active 是一视同仁跳过，留在表里也
        不可能被用到。副本库清掉这 498 条后跑尺子，严格 95% / 宽松 98% 与清之前
        完全一致，确认无损。

        保留历史行（置 invalidated_at 而不是 DELETE），需要时还能查「这条边是什么
        时候因为对端死了而作废」。
        """
        try:
            row = self.db.q1(
                "SELECT count(*) AS c FROM edge WHERE invalidated_at IS NULL AND ("
                "source_id NOT IN (SELECT id FROM memory WHERE state='active') OR "
                "target_id NOT IN (SELECT id FROM memory WHERE state='active'))"
            )
            cnt = int((row["c"] if row else 0) or 0)
            if not cnt:
                return 0
            self.db.execute(
                "UPDATE edge SET invalidated_at=? WHERE invalidated_at IS NULL AND ("
                "source_id NOT IN (SELECT id FROM memory WHERE state='active') OR "
                "target_id NOT IN (SELECT id FROM memory WHERE state='active'))",
                (now_iso(),),
            )
            log.info("dead edges invalidated: %d", cnt)
            return cnt
        except Exception as exc:
            log.info("dead edge prune skipped: %s", exc)
            return 0

    def _drop_indexes(self, mid: str) -> None:
        rowid = self.store._rowid(mid)
        if rowid:
            try:
                self.db.execute("DELETE FROM fts WHERE rowid=?", (rowid,))
            except Exception:
                pass
        try:
            self.db.vec_delete(mid)
        except Exception:
            pass
        # 物理删除时同步清边，否则每轮 gc 淘汰都会留下悬空引用
        try:
            self.db.execute("DELETE FROM edge WHERE source_id=? OR target_id=?", (mid, mid))
        except Exception:
            pass


def prune_admin_logs(db, policy, now, arch_dir=None) -> int:
    """W3-2026-12-05（B-191）：运维日志类表加保留期。

    oplog / state_audit 留 30 天，state_seen 留 90 天。这三张都是纯日志或
    去重缓存，不在检索路径上（oplog 只有 gc 自己看最后一条）。
    2026-12-13 核查：state_seen 已经**没有任何写入点**（代码里搜不到 INSERT，
    实测当天 0 行、检索也不增加），这里的清理只是为把历史残留按 90 天窗口慢慢收掉。
    按 W2 07:50 的口径：**先导再删**，导到 <数据目录>/_archive/ 留档，
    每张表各记一行日志（表名 / 行数 / 导出文件）。
    """
    if not arch_dir:
        # 2026-12-12（0.6.5）：原来默认参数写死 "/data/_archive"，Windows 上会落到盘符根。
        arch_dir = os.path.join(data_root(), "_archive")
    import json as _json
    import os as _os

    def _days(key, dflt):
        try:
            return int(float(policy.get(key, dflt) or dflt))
        except Exception:
            return dflt

    days_map = {
        "oplog": _days("oplog.keep_days", 30),
        "state_audit": _days("state_audit.keep_days", 30),
        "state_seen": _days("state_seen.keep_days", 90),
    }
    arch = arch_dir
    try:
        _os.makedirs(arch, exist_ok=True)
    except Exception:
        pass
    stamp = now.strftime("%Y%m%d-%H%M")
    total = 0
    for tbl, days in days_map.items():
        if days <= 0:
            continue
        col = "day" if tbl == "state_seen" else "ts"
        cutoff = (now - timedelta(days=days)).strftime(
            "%Y-%m-%d" if tbl == "state_seen" else "%Y-%m-%dT%H:%M:%SZ")
        try:
            row = db.q1("SELECT count(*) AS c FROM %s WHERE %s < ?" % (tbl, col), (cutoff,))
            if row is None:
                n = 0
            else:
                try:
                    n = int(row["c"])
                except Exception:
                    n = int(dict(row).get("c") or 0)
            if n <= 0:
                continue
            rows = db.q("SELECT * FROM %s WHERE %s < ?" % (tbl, col), (cutoff,)) or []
            path = _os.path.join(arch, "prune-%s-%s.jsonl" % (tbl, stamp))
            with open(path, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(_json.dumps(dict(r), ensure_ascii=False) + "\n")
            db.execute("DELETE FROM %s WHERE %s < ?" % (tbl, col), (cutoff,))
            log.info("admin log pruned: %s %d rows older than %s -> %s", tbl, n, cutoff, path)
            total += n
        except Exception as exc:
            log.info("admin log prune skipped (%s): %s", tbl, exc)
    if total:
        log.info("admin log prune: %d rows removed (oplog/state_audit/state_seen)", total)
    else:
        log.info("admin log prune: nothing older than the retention window")
    return total


