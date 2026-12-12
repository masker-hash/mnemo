"""管理面板的统计分片：图谱 / 时间线 / 运营榜 / 质量 / 谁在查。

2026-12-12（结构收口第二刀）：从 api.create_app 里搬出来。
原文是 create_app 内的闭包，只用到 settings.db_path，与路由、鉴权、写路径无关，
所以整段搬成纯函数：入参多一个 settings，函数体一字未改。
好处是这一千行里最容易看错的口径注释（reopen_rate、脚手架剔除、时间窗）不再埋在
两个路由装饰器之间，改统计口径时不用同时翻 api.py。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from fastapi import HTTPException

from .config import Settings


def panel_agg(settings: Settings, part: str, limit: int = 160, hours: int = 48, days: int = 0) -> dict[str, Any]:
    """给面板用的统计接口：图谱 / 运营榜 / 写入时间线。

    只读打开 SQLite（mode=ro），与 REST 写路径互不干扰；NAS Web 版对应 agg.php。

    days（2026-12-12 / S22-遗留 3）：星图页底部的"时间窗"滑块一直在传这个参数，
    但这个接口以前不认，于是"拖动没反应"。现在真的按 created_at 过滤，
    并把 span_days/days 回给页面，滑块的位置和刻度才跟数据对得上。
    """
    con = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=6)
    con.row_factory = sqlite3.Row
    try:
        if part == "graph":
            lim = max(30, min(400, int(limit)))
            where = "state IN ('active','cold') AND superseded_by IS NULL"
            args: list[Any] = []
            d = max(0, min(3650, int(days or 0)))
            if d:
                where += " AND created_at >= datetime('now', ?)"
                args.append(f"-{d} days")
            rows = con.execute(
                "SELECT id,title,substr(content,1,80) AS content,kind,scope,importance,state,"
                "access_count,pinned,created_at,updated_at FROM memory "
                "WHERE " + where + " ORDER BY pinned DESC, importance DESC, access_count DESC LIMIT ?",
                (*args, lim),
            ).fetchall()
            ids = {r["id"] for r in rows}
            deg: dict[str, int] = {}
            for r in con.execute(
                "SELECT source_id AS id, count(*) AS c FROM edge WHERE invalidated_at IS NULL GROUP BY source_id"
            ):
                deg[r["id"]] = deg.get(r["id"], 0) + int(r["c"])
            for r in con.execute(
                "SELECT target_id AS id, count(*) AS c FROM edge WHERE invalidated_at IS NULL GROUP BY target_id"
            ):
                deg[r["id"]] = deg.get(r["id"], 0) + int(r["c"])
            edges: list[dict[str, Any]] = []
            for e in con.execute(
                "SELECT source_id,target_id,relation,weight FROM edge "
                "WHERE invalidated_at IS NULL AND weight >= 0.35 ORDER BY weight DESC LIMIT 6000"
            ):
                if e["source_id"] not in ids or e["target_id"] not in ids:
                    continue
                edges.append({
                    "s": e["source_id"], "t": e["target_id"],
                    "rel": e["relation"], "w": round(float(e["weight"]), 3),
                })
                if len(edges) >= 1400:
                    break
            nodes = [{
                "id": r["id"],
                "title": r["title"] or (r["content"] or "")[:24],
                "kind": r["kind"],
                "scope": r["scope"],
                "importance": round(float(r["importance"] or 0), 3),
                "state": r["state"],
                "degree": deg.get(r["id"], 0),
                "pinned": int(r["pinned"] or 0),
                # 星图按 created_at 算"这条几岁了"，没有这两个字段滑块就没法工作
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            } for r in rows]
            span = 0
            try:
                # 用 SQLite 自己算：库里 created_at 有带 T 和不带 T 两种写法，
                # 在 Python 里 strptime 两遍很容易漏一种，julianday 两种都认。
                row = con.execute(
                    "SELECT CAST(julianday('now') - julianday(MIN(created_at)) AS INTEGER) AS d "
                    "FROM memory WHERE state != 'deleted'"
                ).fetchone()
                span = max(0, int(row["d"] or 0)) if row else 0
            except Exception:
                span = 0
            return {"nodes": nodes, "edges": edges,
                    "meta": {"span_days": span, "days": d, "total": len(nodes)}}

        if part == "timeline":
            rows = con.execute(
                "SELECT substr(created_at,1,10) AS d, count(*) AS n FROM memory "
                "WHERE state != 'deleted' GROUP BY d ORDER BY d DESC LIMIT 60"
            ).fetchall()
            return {"days": [{"d": r["d"], "n": int(r["n"])} for r in reversed(rows)]}

        if part == "ops":
            ent: dict[str, int] = {}
            tag: dict[str, int] = {}

            def _jlist(raw: Any) -> list[Any]:
                try:
                    v = json.loads(raw) if raw else []
                except (TypeError, ValueError):
                    return []
                return v if isinstance(v, list) else []

            for r in con.execute("SELECT entities, tags FROM memory WHERE state != 'deleted'"):
                for e in _jlist(r["entities"]):
                    k = str(e).strip()
                    if (2 <= len(k) <= 24 and not re.fullmatch(r"\d+", k)
                            and "\n" not in k and ":" not in k and "/" not in k and "\\" not in k):
                        ent[k] = ent.get(k, 0) + 1
                for t in _jlist(r["tags"]):
                    k = str(t).strip()
                    if k and len(k) <= 20 and not re.fullmatch(r"\d+", k):
                        tag[k] = tag.get(k, 0) + 1
            top_ent = [{"name": k, "count": v} for k, v in sorted(ent.items(), key=lambda x: -x[1])[:30]]
            top_tag = [{"name": k, "count": v} for k, v in sorted(tag.items(), key=lambda x: -x[1])[:30]]
            conflicts = [dict(r) for r in con.execute(
                "SELECT e.source_id, e.target_id, e.relation, e.weight, e.created_at, "
                "m1.title AS src_title, m2.title AS tgt_title FROM edge e "
                "LEFT JOIN memory m1 ON m1.id = e.source_id "
                "LEFT JOIN memory m2 ON m2.id = e.target_id "
                "WHERE e.relation = 'conflict' AND e.invalidated_at IS NULL "
                "ORDER BY e.weight DESC LIMIT 30"
            )]
            states = [{"state": r["state"], "n": int(r["n"])} for r in con.execute(
                "SELECT state, count(*) AS n FROM memory GROUP BY state"
            )]
            return {"entities": top_ent, "tags": top_tag, "conflicts": conflicts, "states": states}
        if part == "quality":
            # 2026-12-06（T-253）：原来的「命中」只看 recall_trace.used_count，可客户端
            # 基本不回传 memory_feedback（今天 3,004 次检索只有 63 次带 used），
            # 拿它算命中率会把人看低十倍。这里改成不依赖客户端自觉的代理口径：
            # 条目被返回之后，有没有在之后又被打开过（last_access_at 晚于本次召回时间）。
            hrs2 = max(1, min(24 * 30, int(hours)))
            since2 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hrs2 * 3600))
            rows2 = con.execute(
                "SELECT ts, client, item_ids, item_count, used_count FROM recall_trace "
                "WHERE ts >= ? ORDER BY ts DESC LIMIT 600",
                (since2,),
            ).fetchall()

            def _ids(raw: Any) -> list[str]:
                try:
                    v = json.loads(raw) if raw else []
                except (TypeError, ValueError):
                    return []
                return [str(x) for x in v] if isinstance(v, list) else []

            trs = [(r["ts"], r["client"], _ids(r["item_ids"]),
                    int(r["item_count"] or 0), int(r["used_count"] or 0),
                    r["item_ids"]) for r in rows2]
            # 2026-12-10（S22）：脚手架客户端不计入总盘。
            # 起因：近 7 天 reopen_rate 0.499，看着像"半数召回被重开"；拆开发现 replay:dsh
            # 一家占了 1849 条被返回里的 910 条——它是回放测试客户端，同样的问句反复打，
            # 天然会把条目光重复捞。真实客户端 doubao-workbench 只有 0.051。这个数不分开，
            # 谁看都会读错。
            # 判定口径：前缀匹配而不是包含匹配，否则真的在用 dsh 会被 ^replay: 之外的
            # "replay" 子串误伤（反过来，也别把 dsh 当 replay:dsh 排掉）。
            _SCAFFOLD_PREFIX = ("replay:", "replay-", "eval", "probe", "s20-selfcheck")

            def _is_scaffold(cli: str) -> bool:
                c = (cli or "").strip().lower()
                if not c:
                    return True                      # 没带端名的内部调用，也不进总盘
                if c.startswith(_SCAFFOLD_PREFIX):
                    return True
                return bool(re.match(r"^s\d+[a-z]?-", c))   # 自测端：s22-rulefirst 这类

            allids: list[str] = []
            seen_ids: set[str] = set()
            for t in trs:
                for mid in t[2]:
                    if mid not in seen_ids:
                        seen_ids.add(mid)
                        allids.append(mid)
            acc: dict[str, str] = {}
            for i in range(0, len(allids), 400):
                chunk = allids[i:i + 400]
                qq = "SELECT id, last_access_at FROM memory WHERE id IN (%s)" % ",".join("?" * len(chunk))
                for r in con.execute(qq, chunk):
                    acc[r["id"]] = r["last_access_at"] or ""
            served = reopened = used = 0
            v_served = v_reopened = v_traces = 0
            sc_names: dict[str, int] = {}
            bc: dict[str, list[int]] = {}
            for ts, cli, ids, ic, uc, raw in trs:
                b = bc.setdefault(cli, [0, 0, 0])
                b[2] += 1
                used += 1 if uc > 0 else 0
                scaf = _is_scaffold(cli)
                if scaf:
                    sc_names[cli] = sc_names.get(cli, 0) + 1
                else:
                    v_traces += 1
                for mid in ids:
                    served += 1
                    b[0] += 1
                    if not scaf:
                        v_served += 1
                    la = acc.get(mid, "")
                    # 严格大于：注入会在同一次请求里 touch，等于自己给自己记一次
                    if la and la > ts:
                        reopened += 1
                        b[1] += 1
                        if not scaf:
                            v_reopened += 1
            clients_q = [{"client": k, "served": v[0], "reopened": v[1], "traces": v[2],
                          "rate": round(v[1] / v[0], 3) if v[0] else 0.0,
                          "scaffold": _is_scaffold(k)}
                         for k, v in sorted(bc.items(), key=lambda x: -x[1][0])[:20]]
            return {
                "hours": hrs2, "since": since2,
                # 顶层数=有效客户端（不含脚手架），这是应该看的那个
                "traces": v_traces, "served": v_served, "reopened": v_reopened,
                "reopen_rate": round(v_reopened / v_served, 3) if v_served else 0.0,
                "all": {"traces": len(trs), "served": served, "reopened": reopened,
                        "reopen_rate": round(reopened / served, 3) if served else 0.0},
                "scaffold": {"traces": len(trs) - v_traces, "served": served - v_served,
                             "clients": [{"client": k, "traces": v} for k, v in
                                         sorted(sc_names.items(), key=lambda x: -x[1])]},
                "used_traces": used,
                "used_rate": round(used / len(trs), 3) if trs else 0.0,
                "note": "顶层 reopen_rate=有效客户端口径（已剔除 replay:/eval*/probe/s20-selfcheck 与自测端，"
                        "见 all / scaffold 两个分块）；reopen_rate 本身是复现率——条目被返回后又被后续检索捞到的比例，"
                        "含同一轮注入触碰，不依赖客户端回传，比 used_rate 可信；"
                        "used_rate=客户端主动回传 memory_feedback 的比例，普遍偏低，只作旁证",
                "clients": clients_q,
            }
        if part == "who":
            # 2026-12-06（T-236）：谁在查记忆库。按端聚合 recall_trace，
            # 顺带给出最近的代表查询。写入侧 memory 表没有 client 列，
            # 所以只报「窗口内新增多少条」，不做假归属。
            hrs = max(1, min(24 * 90, int(hours)))
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hrs * 3600))
            rows = con.execute(
                "SELECT client, count(*) AS n, max(ts) AS last, sum(item_count) AS items "
                "FROM recall_trace WHERE ts >= ? GROUP BY client ORDER BY n DESC LIMIT 40",
                (since,),
            ).fetchall()
            clients = []
            for r in rows:
                smp = con.execute(
                    "SELECT query, ts FROM recall_trace WHERE ts >= ? AND client = ? "
                    "ORDER BY ts DESC LIMIT 4",
                    (since, r["client"]),
                ).fetchall()
                clients.append({
                    "client": r["client"],
                    "n": int(r["n"]),
                    "last": r["last"],
                    "items": int(r["items"] or 0),
                    "samples": [{"q": (s["query"] or "")[:60], "ts": s["ts"]} for s in smp],
                })
            # 写入侧 memory 表有 source 列（写入时没填就用端名兜底），
            # 所以「谁在写」可以按来源真算，不用猜。
            writers = [{"source": r["s"], "n": int(r["n"])} for r in con.execute(
                "SELECT COALESCE(NULLIF(source,''),'(未填来源)') AS s, count(*) AS n FROM memory "
                "WHERE created_at >= ? AND state != 'deleted' GROUP BY s ORDER BY n DESC LIMIT 15",
                (since,),
            )]
            wrote = sum(w["n"] for w in writers)
            # 端名脏数据（T-252）直接标出来，免得报表里混进长句还看不出来
            dirty_w = [w for w in writers if len(w["source"]) > 24]
            return {"hours": hrs, "since": since, "clients": clients,
                    "writers": writers, "wrote": int(wrote),
                    "dirty_writers": dirty_w}

    finally:
        con.close()
    raise HTTPException(404, "unknown panel part")
