"""维护与统计一族：stats / 快照 / 归档 / 导入导出 / 增长与回收。

S5（T-429 P2-3）：从 store.py 的 MemoryStore 迁出，mixin 方式挂回主类。
方法体一字未改（保留 4 空格缩进）。
"""
from __future__ import annotations

# 2026-12-11（R2）：显式声明最常用的 stdlib 名（原靠 storekit 的 star import 带进来）
import json  # noqa: F401
import time  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403
from .config import data_root


class MaintMixin:
    def stats(self) -> dict[str, Any]:
        counts = {}
        for r in self.db.q("SELECT state, count(*) AS n FROM memory GROUP BY state"):
            counts[r["state"]] = r["n"]
        by_kind = {r["kind"]: r["n"] for r in self.db.q("SELECT kind, count(*) AS n FROM memory GROUP BY kind")}
        kind_gap = self._stats_kind_gap()
        by_scope = {r["scope"]: r["n"] for r in self.db.q("SELECT scope, count(*) AS n FROM memory GROUP BY scope")}
        edges = {r["relation"]: r["n"] for r in self.db.q("SELECT relation, count(*) AS n FROM edge GROUP BY relation")}
        db_size = self.s.db_path.stat().st_size if self.s.db_path.exists() else 0
        avg_ret = self.db.q1("SELECT avg(retention) AS r FROM memory WHERE state!='deleted'")["r"] or 0
        by_source = {
            r["source"]: r["n"]
            for r in self.db.q("SELECT source, count(*) AS n FROM memory WHERE state!='deleted' GROUP BY source")
        }
        by_client = self._stats_by_client()
        trace_clients = self._stats_trace_clients()
        since_24h = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
        writes_24h = self.db.q1("SELECT count(*) AS n FROM memory WHERE created_at >= ?", (since_24h,))["n"]
        cross_dup = self.db.q1(
            "SELECT count(*) AS n FROM (SELECT content_hash FROM memory WHERE state!='deleted' "
            "GROUP BY content_hash HAVING count(DISTINCT scope) >= 2)"
        )["n"]
        conflicts = {
            r["status"]: r["n"]
            for r in self.db.q("SELECT status, count(*) AS n FROM conflict GROUP BY status")
        }
        forgetting = self._stats_forgetting()
        vis = self._stats_vis()
        index_health = self._stats_index_health()
        return {
            "db_path": str(self.s.db_path),
            "db_bytes": db_size,
            "counts": counts,
            "by_kind": by_kind,
            "kind_gap": kind_gap,
            "trace_clients": trace_clients,
            "by_scope": by_scope,
            "edges": edges,
            "avg_retention": round(float(avg_ret), 3),
            "embed_model": self.embedder.name,
            "embed_quality": self.embedder.quality,
            "embed_remote": getattr(self.s, "embed_backend", "") == "http",
            # 自检页的"上传到 GitHub"要填哪个仓库：来自 data/report_repo.txt，
            # 空着就是"只存本地"。前端只在点击那一刻读它，所以改文件不用重启。
            "report_repo": getattr(self.s, "report_repo", "") or "",
            "vector_backend": self.db.vec_backend,
            "schema_version": self.db.get_meta("schema_version"),
            "writes_since_grow": self.writes_since_grow,
            "last_grow": self.db.get_meta("last_grow_at"),
            "last_gc": self.db.get_meta("last_gc_at"),
            "by_source": by_source,
            "by_client": by_client,
            "writes_24h": writes_24h,
            "cross_scope_duplicates": cross_dup,
            "conflicts": conflicts,
            "merge_shadow": bool(self.s.merge_shadow),
            "forgetting": forgetting,
            "vis": vis,
            "index_health": index_health,
        }

    def _stats_kind_gap(self) -> dict:
        """活库里哪些 kind 没进 half_life_by_kind，只能按 half_life_days 兜底。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-11（待办四十五）：分档覆盖缺口。某类记忆的半衰期若没在
        # half_life_by_kind（或 decay.KIND_HALF_LIFE）里显式出现，就会按 half_life_days
        # 兜底 —— 而兜底值是可调的，容器 env 一度就是 21 天。这类「悄悄走兜底」的状态
        # 以前没有任何地方报，只能靠人翻代码。这里把活库里没覆盖的 kind 直接摊到面板上。
        # 只报数，不改行为；算不出来就空着，绝不影响 /health。
        kind_gap: dict = {}
        try:
            from .decay import half_life_map
            _hmap = half_life_map(self.db.policy())
            _active_kinds = {r["kind"]: r["n"] for r in self.db.q(
                "SELECT kind, count(*) AS n FROM memory WHERE state='active' GROUP BY kind")}
            _miss = {k: n for k, n in _active_kinds.items() if k and k not in _hmap}
            kind_gap = {
                "uncovered": _miss,
                "count": sum(_miss.values()),
                "fallback_days": float(self.db.policy().get("half_life_days") or 0) or None,
                "ok": not _miss,
            }
        except Exception as exc:
            kind_gap = {"error": repr(exc)[:120]}
        return kind_gap

    def _stats_by_client(self) -> dict:
        """近 7 天按端名计数（all / http），并把回放类端单列成一档。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-05（W4 T-1205-48）：按端名计数。by_source 数的是 source 列（来源类型），
        # 答不了「哪个端写的、有多少没带端名」。这里按 meta.client（端名）数近 7 天两份：
        # all = 全部写入（含库内后台进程），http = 其中走接口写入的。
        # unknown = 没带端名、或被兜底成 unknown-* 的。只读；出错不影响其余字段。
        by_client: dict = {}
        try:
            from .storekit import is_scaffold_client
            since7 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 86400))

            def _by_client(where: str, args: tuple) -> dict:
                tot = unknown = 0
                m: dict = {}
                for r in self.db.q(
                    "SELECT coalesce(nullif(json_extract(meta,'$.client'),''),'') AS c, count(*) AS n "
                    "FROM memory WHERE created_at >= ? AND " + where + " GROUP BY c", args
                ):
                    tot += r["n"]
                    if not r["c"] or r["c"].startswith("unknown"):
                        unknown += r["n"]
                    else:
                        m[r["c"]] = r["n"]
                return {"total": tot, "unknown": unknown,
                        "unknown_ratio": round(unknown / tot, 3) if tot else 0.0, "by_client": m}

            by_client = {
                "window": "7d",
                "all": _by_client("1=1", (since7,)),
                "http": _by_client("coalesce(json_extract(meta,'$.client_ip'),'')<>''", (since7,)),
            }
            # 2026-12-11（待办四十六）：写入/检索两个端名口径都要能分开看回放。
            # 读 trace 一时的实测：近 7 天 3016 条 trace 里 2513 条是 replay:dsh（83%），
            # 它一家 2 分钟能打 158 次，把 p95 抬到 659ms。分开报之后，
            # 「各端使用量」「注入率」这类数才不会被人当成真实使用读错。
            for _k in ("all", "http"):
                _m = by_client[_k].get("by_client") or {}
                _scaf = {c: n for c, n in _m.items() if is_scaffold_client(c)}
                _human = {c: n for c, n in _m.items() if c not in _scaf}
                by_client[_k]["scaffold"] = _scaf
                by_client[_k]["human_by_client"] = _human
        except Exception as exc:
            by_client = {"error": repr(exc)[:140]}
        return by_client

    def _stats_trace_clients(self) -> dict:
        """recall_trace 近 7 天的端名构成：回放占了多大比例。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-11（待办四十六）：trace 侧的端名构成。只做一次 GROUP BY，
        # 不给 /health 加负担；scaffold_share 就是"这条 trace 表有多少被回放占着"。
        trace_clients: dict = {}
        try:
            from .storekit import is_scaffold_client as _isc
            since7t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 86400))
            rows_t = self.db.q(
                "SELECT coalesce(nullif(client,''),'') AS c, count(*) AS n FROM recall_trace "
                "WHERE ts >= ? GROUP BY c", (since7t,))
            tot = sum(int(r["n"]) for r in rows_t)
            scaf = sum(int(r["n"]) for r in rows_t if _isc(r["c"]))
            human = sorted(((r["c"] or "(空)", int(r["n"])) for r in rows_t
                            if not _isc(r["c"])), key=lambda x: -x[1])[:8]
            trace_clients = {
                "window": "7d", "total": tot, "scaffold": scaf,
                "scaffold_share": round(scaf / tot, 3) if tot else 0.0,
                "human_total": tot - scaf,
                "top_human": [{"client": c, "n": n} for c, n in human],
                "note": ("recall_trace 里回放/评测端（replay:*/eval*/probe*）占了大头。"
                         "凡是按 trace 算使用量、注入率、死知识的数，都要先剔掉 scaffold；"
                         "否则会把回放读成真实使用（实测 83%）。"),
            }
        except Exception as exc:
            trace_clients = {"error": repr(exc)[:140]}
        return trace_clients

    def _stats_forgetting(self) -> dict:
        """遗忘侧观测：模式、阈值、容量占用、上次 gc 与下次到期。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-05（W1-#098）：遗忘侧观测。遗忘引擎会改 state 和 retention，
        # 而排序读 retention（W1-#097 实证：它刷一次就能让 98 题掉 1 题）。
        # 这块只读：模式、阈值、容量占用、上次 gc 摘要、到期时间，一眼能看全。
        pol: dict = {}
        try:
            pol = {r["key"]: r["value"] for r in self.db.q("SELECT key, value FROM policy")}
        except Exception:
            pol = {}

        def _pol(key, dflt):
            v = pol.get(key)
            if v not in (None, ""):
                # policy 值在库里是 JSON 编码的字符串（'"5000"'、'"decay"'），先解一层
                v2 = v
                if isinstance(v, str):
                    try:
                        v2 = json.loads(v)
                    except Exception:
                        v2 = v
                try:
                    return float(v2)
                except (TypeError, ValueError):
                    return v2
            return getattr(self.s, key.replace(".", "_"), dflt)

        cap_max = int(float(_pol("max_active", 5000) or 5000))
        try:
            cap_used = self.db.q1(
                "SELECT count(*) AS n FROM memory WHERE state='active' "
                "AND scope NOT LIKE 'bench:%' AND scope NOT LIKE 'ext:%'"
            )["n"]
            exempt_n = self.db.q1(
                "SELECT count(*) AS n FROM memory WHERE state='active' "
                "AND (scope LIKE 'bench:%' OR scope LIKE 'ext:%')"
            )["n"]
        except Exception:
            cap_used, exempt_n = 0, 0
        # 2026-12-10（S20）："上次 gc 是什么时候"以 oplog 为准，meta 里的 last_gc_at 只作兜底。
        # 病根：meta 停在 2026-12-09T11:33:05Z，而 oplog 里 2026-12-10T09:49:08Z 还有一次，
        # 面板拿 meta 算 next_due，显示成"逾期"，实际 gc 一直在跑（而且 11:33Z 是 UTC，
        # 折本地 19:33，没到点）。两处口径不一致，报警就不可信 —— 当天误判过两次。
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        last_gc = None
        oplog_gc_ts = None
        try:
            row = self.db.q1("SELECT detail, ts FROM oplog WHERE op='gc' ORDER BY id DESC LIMIT 1")
            if row:
                oplog_gc_ts = row["ts"]
                last_gc = {"ts": row["ts"], "detail": json.loads(row["detail"]) if row["detail"] else None}
        except Exception:
            last_gc = None

        last_gc_at = oplog_gc_ts or self.db.get_meta("last_gc_at")
        gap_h = None
        next_due = None

        def _parse_utc(value: str):
            """ISO 时间容错解析：接受带 Z、带 +00:00、带小数秒、不带时区四种写法。"""
            s = str(value or "").strip()
            if not s:
                return None
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                d = _dt.fromisoformat(s)
            except Exception:
                try:
                    d = _dt.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
                except Exception:
                    return None
            if d.tzinfo is None:
                d = d.replace(tzinfo=_tz.utc)
            return d.astimezone(_tz.utc)

        try:
            last_dt = _parse_utc(last_gc_at) if last_gc_at else None
            if last_dt is not None:
                gap_h = round((_dt.now(_tz.utc) - last_dt).total_seconds() / 3600.0, 2)
                max_gap = float(getattr(self.s, "gc_max_gap_h", 24) or 24)
                next_due = (last_dt + _td(hours=max_gap)).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass
        forgetting = {
            "mode": _pol("forget.mode", "decay"),
            "cold_threshold": _pol("cold_threshold", 0.35),
            "archive_threshold": _pol("archive_threshold", 0.12),
            "immunity_importance": _pol("immunity_importance", 0.75),
            "capacity": {
                "max_active": cap_max,
                "used": cap_used,
                "exempt_bench_ext": exempt_n,
                "ratio": round(cap_used / cap_max, 3) if cap_max else None,
                "exempt_prefixes": ["bench:", "ext:"],
            },
            "last_gc_at": last_gc_at,
            "hours_since_gc": gap_h,
            "next_due_at": next_due,
            "last_gc": last_gc,
        }
        return forgetting

    def _stats_vis(self) -> dict:
        """隐私档位一致性：清单与标签双源的缺口，算完顺手补清单。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-05（W1-#101）：隐私档位一致性观测。
        # 档位由「清单 + 标签」双源共同生效（清单命中或标签命中都会挡，owner 优先），
        # 双源不一致时行为仍对，但排查会误判（W1-#099 已误判过一次）。
        # 这里把不一致摊到面板上，谁写的谁一目了然。
        vis: dict = {}
        try:
            def _vcnt(where: str) -> int:
                return self.db.q1(
                    "SELECT count(*) AS n FROM memory WHERE state='active' AND " + where)["n"]

            by_level = {
                "owner": _vcnt("tags LIKE '%vis:owner%'"),
                "sealed": _vcnt("tags LIKE '%vis:sealed%'"),
                "digest": _vcnt("tags LIKE '%vis:digest%'"),
                "open": _vcnt("tags LIKE '%vis:open%'"),
                "family": _vcnt("tags LIKE '%vis:family%'"),
                "untagged": _vcnt("tags NOT LIKE '%vis:%'"),
            }
            overlap = _vcnt("tags LIKE '%vis:owner%' AND tags LIKE '%vis:sealed%'")
            # 2026-12-10（S20）：缺口只在"能被下发的那一层"（state='active'）两侧比对。
            # 病根：清单文件装的是全状态 id，而标签侧只算 active，两边域不一样 ——
            # 实测清单 210 条里 184 条是墓碑、owner 侧 60 条全是 archived/superseded，
            # 于是 ok 长期 false，面板天天报"漏标"，实际一条线上记忆都没漏。
            # 现在：清单/标签都先收敛到 active 再比；清单里的过期 id 另开 list_stale 上报，
            # 那是维护噪音，不是缺口。
            active_ids = {r["id"] for r in self.db.q(
                "SELECT id FROM memory WHERE state='active'")}
            sealed_ids = {r["id"] for r in self.db.q(
                "SELECT id FROM memory WHERE state='active' AND tags LIKE '%vis:sealed%'")}
            owner_tag_ids = {r["id"] for r in self.db.q(
                "SELECT id FROM memory WHERE state='active' AND tags LIKE '%vis:owner%'")}
            from .vis_filter import _read_ids, SEALED_FILE, OWNER_FILE
            file_sealed = set(_read_ids(SEALED_FILE))
            file_owner = set(_read_ids(OWNER_FILE))
            file_sealed_live = file_sealed & active_ids
            file_owner_live = file_owner & active_ids
            vis = {
                "by_level": by_level,
                "list_counts": {"sealed": len(file_sealed), "owner": len(file_owner)},
                "list_stale": {"sealed": len(file_sealed - active_ids),
                               "owner": len(file_owner - active_ids)},
                "overlap_owner_sealed": overlap,
                "tag_only_sealed": len(sealed_ids - file_sealed_live),
                "list_only_sealed": len(file_sealed_live - sealed_ids),
                "sealed_in_owner_list": len(file_sealed & file_owner),
                "owner_tag_missing_in_list": len(owner_tag_ids - file_owner_live),
                "ok": (len(sealed_ids - file_sealed_live) == 0
                       and len(file_sealed_live - sealed_ids) == 0
                       and len(owner_tag_ids - file_owner_live) == 0),
                "note": ("档位由清单与标签双源生效，owner 优先、装载时自愈剔除交集。"
                         "ok 判「active 记忆上标签与名单是否零缺口」；清单里指向墓碑/归档的"
                         "过期 id 记在 list_stale，是维护噪音不算缺口（2026-12-10 修）。"
                         "overlap 与 sealed_in_owner_list 是 W1-#110 的多桶双保险，"
                         "属设计内交集，不算缺陷。"),
            }
        except Exception as exc:  # 绝不让观测面把 /health 带崩（规则 92 的教训）
            vis = {"error": repr(exc)[:140]}

        # 2026-12-11（S22）：档位自愈。
        # 写口已经改成实时补写清单（write_ops 调 vis_filter.note_level），但历史存量、
        # 批量导入、绕过 write_ops 的改档仍可能留下「标签有、清单无」的漂移 —— 而
        # vis.ok 是上线.ps1 第 6 步的硬闸门，一条这样的记忆就能把整条上线流程拦死
        # （2026-12-10 23:46 真实发生过）。这里在算完缺口后顺手补清单：
        # 只追加「本来就有 vis 标签的 id」，不做任何档位判断，幂等，单次上限 200 条，
        # owner 的不进 sealed（reload() 会把 owner 从 sealed 剔掉，写进去只是噪音）。
        # 失败只记 healed_error，观测面永远不因为补齐而崩。
        if isinstance(vis, dict) and not vis.get("error"):
            try:
                from .vis_filter import note_level
                _miss_sealed = [x for x in (sealed_ids - file_sealed_live) if x not in owner_tag_ids][:200]
                _miss_owner = list(owner_tag_ids - file_owner_live)[:200]
                _healed = sum(1 for _m in _miss_sealed if note_level("sealed", _m))
                _healed += sum(1 for _m in _miss_owner if note_level("owner", _m))
                if _healed:
                    file_sealed = set(_read_ids(SEALED_FILE))
                    file_owner = set(_read_ids(OWNER_FILE))
                    file_sealed_live = file_sealed & active_ids
                    file_owner_live = file_owner & active_ids
                    vis.update({
                        "list_counts": {"sealed": len(file_sealed), "owner": len(file_owner)},
                        "list_stale": {"sealed": len(file_sealed - active_ids),
                                       "owner": len(file_owner - active_ids)},
                        "tag_only_sealed": len(sealed_ids - file_sealed_live),
                        "list_only_sealed": len(file_sealed_live - sealed_ids),
                        "owner_tag_missing_in_list": len(owner_tag_ids - file_owner_live),
                        "ok": (len(sealed_ids - file_sealed_live) == 0
                               and len(file_sealed_live - sealed_ids) == 0
                               and len(owner_tag_ids - file_owner_live) == 0),
                        "healed": _healed,
                    })
                    log.warning("档位自愈：补写清单 %d 条（sealed %d / owner %d）",
                                _healed, len(_miss_sealed), len(_miss_owner))
            except Exception as exc:
                if isinstance(vis, dict):
                    vis["healed_error"] = repr(exc)[:120]
        return vis

    def _stats_index_health(self) -> dict:
        """fts/vec 的幽灵行与维度一致性；索引行数 ≫ 活记忆时一眼能看出。

        2026-12-13（0.6.33）：从 stats() 整块搬出，方法体逐行未改；
        目的只是让 stats 能一眼看出"一共观测哪几块"。
        """
        # 2026-12-10（S21）：索引体检。fts/vec 的"幽灵行"（索引里有、记忆已删）
        # 一直是隐形的：2026-12-10 实测各 7123 条（占索引 65%），检索每次白扫，
        # 整库为此胖了 57MB，而面板一个字都不报。现在挂进 stats，一眼能看出
        # "索引行数 ≫ 活记忆"这件事，gc 侧也会自愈（forgetting.run 里带了清理）。
        try:
            fts_rows = int(self.db.q1("SELECT count(*) AS c FROM fts_content")["c"])
            fts_ghost = int(self.db.q1(
                "SELECT count(*) AS c FROM fts_content f WHERE NOT EXISTS "
                "(SELECT 1 FROM memory m WHERE m.rowid=f.id AND m.state!='deleted')")["c"])
            vec_rows = int(self.db.q1("SELECT count(*) AS c FROM vec_index_rowids")["c"])
            vec_ghost = int(self.db.q1(
                "SELECT count(*) AS c FROM vec_index_rowids v WHERE NOT EXISTS "
                "(SELECT 1 FROM memory m WHERE m.id=v.id AND m.state!='deleted')")["c"])
            idx_live = int(self.db.q1("SELECT count(*) AS c FROM memory WHERE state='active'")["c"])
            index_health = {
                "fts_rows": fts_rows, "fts_ghost": fts_ghost,
                "vec_rows": vec_rows, "vec_ghost": vec_ghost,
                "active": idx_live,
                # 2026-12-11（T4）：vec0 表写死的维度 vs 当前模型维度。
                # 不一致时写入全失败但服务照常 ok=True，只看 vec_rows 会误判成"索引还没建"。
                "vec_dim": int(getattr(self.db, "vec_dim_actual", 0) or 0),
                "embed_dim": int(getattr(self.db, "embed_dim", 0) or 0),
                "vec_dim_mismatch": bool(getattr(self.db, "vec_dim_mismatch", False)),
                "vec_skipped": int(getattr(self.db, "vec_skipped", 0) or 0),
                "ok": (fts_ghost == 0 and vec_ghost == 0
                       and not bool(getattr(self.db, "vec_dim_mismatch", False))),
                "note": ("幽灵行=索引里有、记忆已删（state='deleted'）的行。"
                         "不为 0 说明有删除路径没走 _drop_indexes，gc 下一轮会自愈；"
                         "fts 清理后会顺手 optimize。"
                         "vec_dim_mismatch=true 表示 vec0 维度与当前向量模型不一致，"
                         "此时向量写入全部被跳过、检索退化为字面通道。"),
            }
        except Exception as exc:
            index_health = {"error": repr(exc)[:140]}
        return index_health
    def backfill_doc_chunks(
        self,
        *,
        min_chars: int = 1500,
        limit: int = 0,
        dry_run: bool = False,
        kinds: tuple[str, ...] = ("doc",),
        skip_ext: bool = True,
        max_chars: int = 0,
    ) -> dict[str, Any]:
        """给"没分块的长文档"补 doc_chunk（P2.8）。

        起因：库里 105 篇 1500~7600 字的 doc 是文档导入进来的，没走 ingest()，
        所以整篇只编码了前 512 token，后半段在向量层完全不可见（实测 active 里
        真实长度 >512 token 的 145 条，10.8%）。

        复用 ingest 的 split_chunks 规则补子块；子块检索时会折回父条只占一个槽位
        （见 _chunk_parent_id），不会让长文刷屏。
        幂等：已有同 parent_id 子块的文档直接跳过。

        2026-12-10（S2）：`kinds` 参数原来写死 kind='doc'。实测「Magpie NAS 网关速查」
        （4,188 字的 rule）这种长条目，整条只编码了前 512 token，问它后半段的小节
        （"怎么判断网关在线"）永远进不了前五（Q57）。现在允许把同一条流水用到
        rule / fact / procedure 上——子块照样折回父条只占一个槽位，不会刷屏；
        档位由 `_lift_chunks_to_parent` 兜底，块不会比父条更公开。
        """
        pol = self.db.policy()
        cmin = int(pol.get("ingest.chunk_min", 240) or 240)
        cmax = int(pol.get("ingest.chunk_max", 400) or 400)
        _ph = ",".join("?" * len(kinds))
        # 2026-12-10（S3-5）：两个"别乱补"的边界。
        # skip_ext：外挂笔记 ext:*（EdgeEver 430 篇、2.3MB 正文）默认不进检索
        #   （见 insight「笔记块稀释要默认排除」），给它们补块等于给不参与检索的
        #   内容编码，白占存储和 KNN 扫描；要看那些笔记时 include_ext 会整条取。
        # max_chars：超过这个长度的整篇搬运件（CONFIG-LOCK 17 篇 × 12,000 字那种）
        #   一次能切出几百块，会把结果槽位冲散，留给人工按需补。
        _w = ["state='active'", f"kind IN ({_ph})", "length(content) >= ?"]
        _p = list(kinds) + [min_chars]
        if skip_ext:
            _w.append("scope NOT LIKE 'ext:%'")
        if max_chars:
            _w.append("length(content) <= ?")
            _p.append(int(max_chars))
        docs = self.db.q(
            "SELECT id, scope, content, source, actor, title FROM memory "
            "WHERE " + " AND ".join(_w) +
            " ORDER BY length(content) DESC",
            _p,
        )
        # 2026-12-10（S3-5）：`limit` 原来在**遍历前**截断（docs[:limit]），
        # 于是"最长的那 6 条都已经有块"时，新的长条目永远轮不到——定时自动补块
        # 会被最长几条一直挡住，等于白跑。改成按"实际补了几条"计数：
        # 已补满 limit 条才停，跳过的（已有块 / 切不出块）不占配额。
        chunked = skipped = n_chunks = 0
        for d in docs:
            if limit and chunked >= limit:
                break
            has = self.db.q(
                "SELECT 1 FROM memory WHERE kind='doc_chunk' AND meta LIKE ? AND meta LIKE ? LIMIT 1",
                ["%parent_id%", f"%{d['id']}%"],
            )
            if has:
                skipped += 1
                continue
            pieces = split_chunks(d["content"] or "", cmin, cmax)
            if len(pieces) <= 1:
                skipped += 1
                continue
            chunked += 1
            if dry_run:
                continue
            made = []
            for i, ch in enumerate(pieces, start=1):
                _r = self.remember(
                    ch,
                    kind="doc_chunk",
                    scope=d["scope"],
                    title=f"{(d['title'] or (d['content'] or '')[:20])} · 第{i}段",
                    source=d["source"],
                    actor=d["actor"],
                    meta={"parent_id": d["id"], "seq": i, "backfill": "p28"},
                    dedupe=False,
                    trigger_grow=False,  # 补块不触发后台抽事实线程
                )
                made.append(_r["id"])
                n_chunks += 1
            self._lift_chunks_to_parent(d["id"], made, actor="backfill")
        return {
            "docs": len(docs),
            "chunked": chunked,
            "skipped": skipped,
            "chunks": n_chunks,
            "dry_run": dry_run,
        }
    def _lift_chunks_to_parent(
        self, parent_id: str, chunk_ids: list[str], actor: str = ""
    ) -> int:
        """子块档位不得低于父条（W1-#112）。

        起因：ingest() 逐块调 remember()，块档位只按「这一段正文」判。父条整篇
        被判封禁/整理稿，段落单独看往往干净，于是块停在 vis:open；只读门按
        公开名单直接放行，等于把封条拆了。2026-12-05 实测 740 条这种块。

        只升不降：块比父条更敏感（段落里出现手机号而父条摘要没有）时保持原档。
        父条已删 / 不存在则不动，交给孤儿处理流程。
        """
        if not parent_id or not chunk_ids:
            return 0
        pri = {"owner": 4, "sealed": 3, "family": 2, "digest": 1, "open": 0}

        def lv(tags):
            rank, best = -1, ""
            for t in tags:
                if isinstance(t, str) and t.startswith("vis:"):
                    k = t[4:]
                    if pri.get(k, -1) > rank:
                        rank, best = pri[k], k
            return best

        prow = self.db.q1("SELECT tags, state FROM memory WHERE id=?", (parent_id,))
        if not prow or prow["state"] != "active":
            return 0
        try:
            ptags = json.loads(prow["tags"] or "[]")
        except Exception:
            ptags = []
        plv = lv(ptags)
        if not plv or plv == "open":
            return 0
        lifted = 0
        for cid in chunk_ids:
            crow = self.db.q1("SELECT tags FROM memory WHERE id=?", (cid,))
            if not crow:
                continue
            try:
                ct = json.loads(crow["tags"] or "[]")
            except Exception:
                ct = []
            clv = lv(ct)
            if pri.get(clv, -1) >= pri.get(plv, -1):
                continue
            keep = [t for t in ct if not (isinstance(t, str) and t.startswith("vis:"))]
            keep.append("vis:" + plv)
            self.db.execute(
                "UPDATE memory SET tags=?, revision=COALESCE(revision,1)+1 WHERE id=?",
                (json.dumps(sorted(set(keep)), ensure_ascii=False), cid),
            )
            self.db.oplog(
                "vis_inherit", cid,
                {"from": clv or "none", "to": plv, "parent": parent_id}, actor=actor,
            )
            lifted += 1
        if lifted:
            self.db.commit()
        return lifted
    def _snapshot(self, row, reason: str = "update") -> None:
        """把一条记忆被覆盖前的样子存进 memory_history（#88，2026-12-04）。

        为什么要有：全库 531 条 active 条 revision>1 且 valid_to 为空，旧正文被
        原地 UPDATE 冲掉，oplog 又不存正文，这些历史已经无法重建。双时态真正的
        短板不在检索，在写入路径 —— 没有历史版本可召回。
        从今起每次覆盖正文前先留底，历史才有得回看。

        刻意做成旁路：快照失败只记 warning，绝不阻断写入。
        正文没真变（只改标题、标签、状态）不快照，免得表里堆垃圾。
        """
        try:
            self.db.execute(
                "INSERT INTO memory_history(mid, revision, title, content, tags, meta,"
                " state, scope, kind, importance, valid_from, valid_to, superseded_by,"
                " archived_at, reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["id"], row["revision"], row["title"], row["content"],
                    row["tags"], row["meta"], row["state"], row["scope"],
                    row["kind"], row["importance"], row["valid_from"],
                    row["valid_to"], row["superseded_by"], now_iso(), reason,
                ),
            )
        except Exception as exc:
            log.warning("memory_history snapshot failed for %s: %s", row["id"], exc)
    def _archive_changelog(self, content: str, source: str, actor: str, scope: str) -> None:
        """把判为 changelog 的内容追加到月度 jsonl 归档，不进库、不占待审池。

        2026-12-04：这批东西（改造报告 / 备份清单 / 部署哈希 / 目录树）一度每天几十条
        堆进 inbox，既不该进检索池、又不会被裁员逻辑判重、30 天到期前也没人捞，
        把主人真原话压得看不见。归档保留 grep 可查，写入失败只记日志，绝不挡主流程。
        """
        try:
            d = os.path.join(data_root(), "archive")
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, "changelog-%s.jsonl" % time.strftime("%Y%m"))
            rec = {"ts": now_iso(), "source": source, "actor": actor,
                   "scope": scope, "content": content}
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as exc:
            log.warning("archive changelog failed: %s", exc)
    def _recent_queries(self, limit: int = 900) -> list[str]:
        nowt = time.time()
        if nowt - float(self._QRY_CACHE.get("ts") or 0.0) < 600:
            return list(self._QRY_CACHE.get("items") or [])
        items: list[str] = []
        try:
            rows = self.db.q(
                "SELECT query FROM recall_trace WHERE length(query) BETWEEN 6 AND 40"
                " AND query NOT LIKE '%|%' AND query NOT LIKE '%=%'"
                " GROUP BY query ORDER BY MAX(ts) DESC LIMIT ?",
                (limit,),
            )
            items = [str(r[0]) for r in rows if r and r[0]]
        except Exception as exc:
            log.warning("recent_queries skipped: %s", exc)
        self._QRY_CACHE = {"ts": nowt, "items": items}
        return list(items)
    def _shadow_dump(self, mid: str, content: str, facts: list) -> None:
        """影子抽取落盘：/data/shadow/extract-YYYYMMDD.jsonl，一行一条记忆。

        为什么用文件而不是建表：
        ① 影子数据是「样本」，不是「记忆」，不该进检索库、不该占 profile 表；
        ② 建表要改 schema，回滚就得删表；文件坏了直接扔，零风险；
        ③ 核准确率是离线分析，jsonl 直接喂给脚本就行。
        抽不出事实也记一行（n=0），否则"漏抽率"根本算不出来。
        """
        try:
            root = os.path.join(str(self.s.data_dir), "shadow")
            os.makedirs(root, exist_ok=True)
            day = time.strftime("%Y%m%d")
            rec = {
                "ts": now_iso(), "mid": mid, "n": len(facts), "facts": facts,
                "text": (content or "")[:400],
            }
            with open(os.path.join(root, "extract-%s.jsonl" % day), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                self.db.oplog("profile_extract_shadow", mid, {"n": len(facts)}, actor="extract")
            except Exception:
                pass
        except Exception as exc:      # 影子模式绝不能因为写文件失败而影响主流程
            log.info("shadow dump failed: %s", exc)
    def try_grow(self, reason: str = "api", dry: bool = False) -> dict[str, Any]:
        """非阻塞版：已有任务在跑就立刻返回，避免多端同时触发把 CPU 打满。

        2026-12-05（W1-#100）：补 dry。原来 api.py 的 /v1/grow 路由按 dry 调用本方法，
        而本方法不接这个参数，于是 POST /v1/grow 一直 TypeError→500，一次都没成功过。
        GrowthEngine.run 本来就支持 dry（dry=True 只算候选与聚类，不写库），这里透传即可。
        """
        if not self._grow_lock.acquire(blocking=False):
            raise RuntimeError("已有反思任务在运行")
        try:
            from .growth import GrowthEngine

            return GrowthEngine(self).run(reason=reason, dry=dry)
        finally:
            self._grow_lock.release()
    def try_gc(self, apply: bool = True) -> dict[str, Any]:
        if not self._gc_lock.acquire(blocking=False):
            raise RuntimeError("已有遗忘任务在运行")
        try:
            return self.gc(apply=apply)
        finally:
            self._gc_lock.release()
    def gc(self, apply: bool = True) -> dict[str, Any]:
        from .forgetting import ForgettingEngine

        return ForgettingEngine(self).run(apply=apply)
    def grow(self, reason: str = "manual", consolidate: bool = True) -> dict[str, Any]:
        from .growth import GrowthEngine

        with self._grow_lock:
            return GrowthEngine(self).run(reason=reason, consolidate=consolidate)
    def archive(self, mid: str, reason: str = "manual") -> dict[str, Any]:
        """人工归档：置 archived 并打 keep_archived 标记，gc 不会把它捞回 active。

        2026-12-01：只 `UPDATE memory SET state='archived'` 是不够的。imp_cap 模式下
        gc 会把所有 archived 一律回 active（实测干跑 recovered=57，正是当天人工
        清理掉的那批回灌原话），等于**人工归档无效**、清理成果第二天全撤回。
        所以人工归档必须走这个方法留标记。
        """
        row = self.db.q1("SELECT id, meta FROM memory WHERE id=?", (mid,))
        if not row:
            return {"ok": False, "id": mid, "reason": "not found"}
        try:
            meta = json.loads(row["meta"]) if row["meta"] else {}
        except Exception:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        meta["keep_archived"] = True
        meta["keep_archived_reason"] = reason
        now = now_iso()
        self.db.execute(
            "UPDATE memory SET state='archived', meta=?, updated_at=? WHERE id=?",
            (json.dumps(meta, ensure_ascii=False), now, mid),
        )
        self.db.oplog("archive", mid, {"reason": reason}, actor="manual")
        # 2026-12-01：这里原来没有 commit。`db.execute` 只把语句发出去、不提交，
        # 靠调用方或请求结束时的 settle() 收口。走 MCP 时 settle 会替它提交，所以线上
        # 一直看是正常的；但脚本里直接调 archive 再退出，事务就随进程一起没了。
        # 实测副本上连调 12 次 archive 全部返回 ok，state 一个没改（event/active 还是 16）。
        # 写操作必须自己收口，不能指望调用方记得。
        self.db.commit()
        return {"ok": True, "id": mid, "state": "archived", "keep_archived": True}
    def export_jsonl(self, path: str | None = None, *, include_edges: bool = True) -> dict[str, Any]:
        """全量导出为 JSONL：即便将来整体换实现，也能用纯文本把记忆带走。"""
        import io

        buf = io.StringIO()
        rows = self.db.q("SELECT * FROM memory")
        n = 0
        for row in rows:
            d = dict(row)
            d.pop("embedding", None)  # 向量可重算，不写入导出物，避免模型换代后污染
            buf.write(json.dumps({"type": "memory", **d}, ensure_ascii=False) + "\n")
            n += 1
        if include_edges:
            for row in self.db.q("SELECT * FROM edge"):
                buf.write(json.dumps({"type": "edge", **dict(row)}, ensure_ascii=False) + "\n")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(buf.getvalue())
        return {"memories": n, "bytes": len(buf.getvalue()), "path": path}
    def import_jsonl(self, path: str, *, reembed: bool = True) -> dict[str, Any]:
        added = merged = 0
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("type") == "memory":
                    res = self.remember(
                        obj["content"],
                        kind=obj.get("kind"),
                        scope=obj.get("scope", "default"),
                        title=obj.get("title", ""),
                        tags=obj.get("tags") if isinstance(obj.get("tags"), list) else [],
                        source=obj.get("source", "import"),
                        importance=obj.get("importance"),
                        pinned=bool(obj.get("pinned")),
                        meta=obj.get("meta") if isinstance(obj.get("meta"), dict) else {},
                        embed=reembed,
                    )
                    added += 1 if res.get("created") else 0
                    merged += 0 if res.get("created") else 1
        return {"added": added, "merged": merged}
