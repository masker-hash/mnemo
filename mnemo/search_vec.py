"""search_vec

向量近邻与相似度材料（topk、大模型重排、sim 辅助）。

2026-12-13（结构收口第二刀）：从 search_ops.py 的 SearchMixin 整段搬出，
方法体一字未改（含注释与 4 空格缩进）。搬的目的是让"改一路通道只看一个文件"，
不是改行为。入口仍是 MemoryStore(ShortMixin, SearchMixin)，SearchMixin 由各 mixin 组合。
"""
from __future__ import annotations

import json  # noqa: F401
import re  # noqa: F401
import time  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403
from .storekit import RULE_INTENT_Q_RE  # noqa: F401


class VecMixin:
    def _vector_topk(self, qvec: np.ndarray, limit: int, where: str, params: list[Any]) -> list[tuple[str, float]]:
        # T-429 P1-4：policy.vec.engine == 'matrix' 时强制走缓存矩阵路径（A/B 用，默认 auto=sqlite-vec）
        if str((self.db.policy() or {}).get("vec.engine") or "auto") == "matrix":
            ids, mat = self._matrix(where, params)
            if not ids:
                return []
            sims = mat @ np.asarray(qvec, dtype=np.float32)
            order = np.argsort(-sims)[:limit]
            return [(ids[int(i)], float(sims[int(i)])) for i in order]
        if self.db.vec_ready:
            try:
                q = json.dumps([float(x) for x in qvec])
                rows = self.db.q(
                    "SELECT memory_id, distance FROM vec_index WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                    (q, limit * 4),
                )
                # 2026-11-29 换算修正：vec0 用欧氏距离、向量已归一化，d² = 2−2cos，
                # 真实余弦 = 1 − d²/2。旧写法 1 − d/2 会把高相似度算小三分之一
                # （0.9004 真实 → 0.7768 旧值），见交接单第三节与 _metricchk.py。
                ids = [(r["memory_id"], 1.0 - float(r["distance"]) ** 2 / 2.0) for r in rows]
                # perf-20261127：这里只要 id 做权限过滤，别把 embedding 整行拉回来
                # 2026-12-05（W1-#118）：一次检索里本函数会被调 7 次，每次都为权限过滤
                # 全表扫一遍 memory（实测 90ms/次、累计 627ms，占 1.1s 的一多半）。
                # where+params 在同一次检索里完全相同，结果只取决于库版本，于是缓存。
                # 与 matrix 缓存共用 _vec_dirty：写入即失效，不新增一致性风险。
                # 失效信号用 SQLite 的累计写行数：读路径不动它，任何写入都会 +1。
                # 旧写法借 _vec_dirty，但 KNN 走 sqlite-vec 时不经过 _matrix，
                # 没人把 _vec_dirty 复位（实测 search 后恒为 True）→ 缓存 0 命中。
                _ver = getattr(self.db, "conn", None)
                _ver = _ver.total_changes if _ver is not None else 0
                # 2026-12-05（W4 T-1205-51，P0 修正）：旧键是 (where, params, _ver)，
                # 但缓存里存的是「本次这几个候选 id 的可见集合」。同一进程连续检索、
                # 中间没有写入时 _ver 不变，第二道题就会拿到第一道题的候选集合，
                # 自己召回的候选不在里面就被当成不可见丢掉 —— 线上检索的正确性 bug
                # （实证：先问尺子第 1 题，再问 Q72，正确答案直接掉出前五；清缓存即恢复）。
                # 现在把候选 id 序列并进键；候选顺序会变，先排序再去重做键。
                _cand = tuple(sorted({i for i, _ in ids}))
                _akey = (where, tuple(params), _ver, _cand)
                _slots = self._vec_cache.get("allowed")
                if not isinstance(_slots, dict):
                    _slots = {}
                    self._vec_cache["allowed"] = _slots
                if _akey in _slots:
                    allowed = _slots[_akey]
                else:
                    # 只判候选这几个 id 的可见性：把 id IN 放前面走主键 seek，
                    # 实测 34 个约 20ms；而取全集要返回 8692 行、65~105ms，
                    # 分批 IN 又要扫全表。缓存命中后两者都归零。
                    allowed = set()
                    _ids = [i for i, _ in ids]
                    for _i in range(0, len(_ids), 200):
                        _chunk = _ids[_i:_i + 200]
                        allowed |= {r["id"] for r in self.db.q(
                            "SELECT id FROM memory WHERE id IN (" +
                            ",".join("?" * len(_chunk)) + ") AND " + where,
                            _chunk + params)}
                    while len(_slots) >= 4:
                        _slots.pop(next(iter(_slots)))
                    _slots[_akey] = allowed
                out = [(i, s) for i, s in ids if i in allowed][:limit]
                if out:
                    return out
            except Exception as exc:
                log.warning("sqlite-vec knn failed (%s); using numpy", exc)
                self.db._vec_ready = False
        ids, mat = self._matrix(where, params)
        if not ids:
            return []
        sims = mat @ np.asarray(qvec, dtype=np.float32)
        order = np.argsort(-sims)[:limit]
        return [(ids[i], float(sims[i])) for i in order]

    def _large_sims(self, qvec, ids: list[str]) -> dict[str, float]:
        """候选条目的超大模型余弦。没算过的直接跳过、不报错——可以边跑边补。"""
        if qvec is None or not ids:
            return {}
        ph = ",".join("?" * len(ids))
        rows = self.db.q(
            f"SELECT id, embedding_large FROM memory "
            f"WHERE id IN ({ph}) AND embedding_large IS NOT NULL", ids)
        q = np.asarray(qvec, dtype=np.float32)
        qn = float(np.linalg.norm(q)) or 1.0
        out: dict[str, float] = {}
        for r in rows:
            blob = r["embedding_large"]
            if not blob:
                continue
            v = unpack(blob)
            vn = float(np.linalg.norm(v)) or 1.0
            out[r["id"]] = float(np.dot(q, v) / (qn * vn))
        return out

    def _sim_material(self, content: str, meta: dict | None) -> tuple[str, str]:
        text = content
        try:
            raw = (meta or {}).get("raw") if isinstance(meta, dict) else None
            if isinstance(raw, str) and raw.strip():
                r = raw.strip()
                # 2026-12-05（T-1205-93）：raw_src=="content" 说明 raw 只是正文的副本，
                # 不是主人原话。正文改过之后副本就过期了，再拿它当向量材料 =
                # 改正文白改（实测 4639 条卡在这个状态，占活跃库 34%）。
                # 这里把过期副本当不存在，回落到正文；独立原话不受影响。
                if str((meta or {}).get("raw_src") or "") == "content" and r != content.strip():
                    r = ""
                # 2026-11-29 修：原来 raw 一有值就【整段替换】content 当向量材料，
                # 于是 raw 只要写短了（比如把主人的一句指令「重启，拉长」当 raw 传），
                # 正文就完全进不了向量——实测「白板保留期改成一年」那条的余弦只有 0.30，
                # 498 条里排第 233 名，任何问法都捞不到。
                # 原话的价值是「主人自己的用词」，正文的价值是「完整语义」。
                # 2026-11-29 实测定量后分成两档，只改原来出问题的那一档：
                #   ① raw 明显短于正文（不足 40%）：raw 在前 + 正文在后。原来这种 raw 会
                #      整段替换正文，于是「白板保留期改成一年」那条 raw 只写了「重启，拉长」，
                #      余弦只有 0.30、498 条里排第 233，任何问法都捞不到。
                #   ② raw 与正文体量相当（≥40%）：仍照旧只用 raw。这种 raw 本身就是主人
                #      的完整说法，正是要被搜的那份；改成正文反而降分
                #      （实测 Q23「几台电脑之间怎么同步文件」、Q25「备分策略」会掉出前八）。
                if r and len(r) < len(content) * 0.4 and r not in content:
                    text = r + "\n" + content
                elif r:
                    text = r
                else:
                    text = content
                if str(self.db.policy().get("redact.mode") or "on") != "off":
                    text, _ = redact_credentials(text)
        except Exception as exc:      # 原话不可用就退回改写稿，绝不因此改不动记忆
            log.warning("sim_material fallback: %s", exc)
            text = content
        return text, normalize(text)

    def _matrix(self, where: str, params: list[Any]):
        key = (where, tuple(params), self.embedder.name)
        cached = self._vec_cache.get("matrix")
        if cached and not self._vec_dirty and cached["key"] == key:
            return cached["ids"], cached["mat"]
        rows = self.db.q(f"SELECT id, embedding FROM memory WHERE {where} AND embedding IS NOT NULL", params)
        ids: list[str] = []
        vecs: list[np.ndarray] = []
        for r in rows:
            v = unpack(r["embedding"])
            if len(v) == self.s.embed_dim:
                ids.append(r["id"])
                vecs.append(np.asarray(v, dtype=np.float32))
        mat = np.vstack(vecs) if vecs else np.zeros((0, self.s.embed_dim), dtype=np.float32)
        self._vec_cache["matrix"] = {"key": key, "ids": ids, "mat": mat}
        self._vec_dirty = False
        return ids, mat

    def _similar_in_scope(self, vec: np.ndarray, scope: str, limit: int = 3) -> list[tuple[str, float]]:
        where, params = self._where(scope=scope)
        return self._vector_topk(vec, limit, where, params)

    def _similar_cross(self, vec: np.ndarray, kind: str, limit: int = 4) -> list[tuple[str, float]]:
        """跨 scope 找同类候选（P1 判定用）：scope 已降级为来源标签，不再当分区。"""
        where, params = self._where(kinds=[kind])
        return self._vector_topk(vec, limit, where, params)
