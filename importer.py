"""把现有 dsh-mnemon 的历史数据搬进 mnemo（"增强、修补现有实现"的落地步骤）。

只读原库，不动一个字节：直接 open sqlite3 只读连接，逐 store 迁移。
保真项：原始 created_at / updated_at / access_count / importance(1~5 换算) /
deleted 状态 / 原有 edges（temporal / semantic / entity / supersedes）。
印象：Mnemon 的 9 个 store 在本机是 workspace 分区，scope 用目录 uuid 前缀，
可用 --map 传 {"uuid": "scope名"} 覆盖成人类可读的名字。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("mnemo.importer")

RELATION_MAP = {
    "temporal": "temporal",
    "semantic": "semantic",
    "entity": "entity",
    "causal": "causal",
    "supersedes": "supersedes",
}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')")}
    except sqlite3.Error:
        return set()


def import_mnemon(
    store,
    root: str | Path,
    *,
    scope_map: dict[str, str] | None = None,
    include_docs: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    root = Path(root)
    data_dir = root / "data"
    if not data_dir.exists():
        raise FileNotFoundError(f"{data_dir} not found")
    scope_map = scope_map or {}
    totals = {"stores": 0, "insights": 0, "created": 0, "merged": 0, "edges": 0,
              "docs": 0, "skipped": 0, "dry_run": dry_run}
    id_map: dict[str, str] = {}
    edge_rows: list[tuple[str, str, str, float, str, str]] = []

    for sub in sorted(data_dir.iterdir()):
        dbfile = sub / "mnemon.db"
        if not dbfile.is_file():
            continue
        totals["stores"] += 1
        scope = scope_map.get(sub.name, sub.name.split("-")[0])
        conn = sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cols = _columns(conn, "insights")
        ent_col = "entities" if "entities" in cols else "NULL AS entities"
        emb_col = "embedding" if "embedding" in cols else "NULL AS embedding"
        rows = conn.execute(
            f"SELECT id, content, category, importance, tags, {ent_col}, source, access_count, "
            f"created_at, updated_at, deleted_at, {emb_col} FROM insights"
        ).fetchall()
        totals["insights"] += len(rows)
        for r in rows:
            if r["deleted_at"]:
                totals["skipped"] += 1
                continue
            category = (r["category"] or "fact").strip()
            kind = category if category in ("fact", "preference", "rule", "identity", "procedure", "insight", "doc", "event") else "fact"
            tags = []
            try:
                tags = json.loads(r["tags"] or "[]") if isinstance(r["tags"], str) else []
            except Exception:
                pass
            if dry_run:
                totals["created"] += 1
                id_map[r["id"]] = "dry"
                continue
            res = store.remember(
                r["content"], kind=kind, scope=scope, tags=tags, source=f"mnemon:{r['source'] or 'import'}",
                importance=(float(r["importance"]) / 5.0) if r["importance"] else None,
                meta={"mnemon_category": category, "mnemon_id": r["id"]}, trigger_grow=False,
            )
            new_id = res["id"]
            id_map[r["id"]] = new_id
            if res.get("created"):
                totals["created"] += 1
            else:
                totals["merged"] += 1
            # 保真：把原始时间戳与访问次数写回（否则新库的"时近"与"衰减"全被重置）
            store.db.execute(
                "UPDATE memory SET created_at=?, updated_at=?, stored_at=?, last_access_at=?, "
                "access_count=? WHERE id=?",
                (
                    r["created_at"] or r["updated_at"], r["updated_at"] or r["created_at"],
                    r["created_at"] or r["updated_at"], r["updated_at"] or r["created_at"],
                    int(r["access_count"] or 0), new_id,
                ),
            )
        cols_e = _columns(conn, "edges")
        if cols_e:
            for e in conn.execute("SELECT source_id, target_id, edge_type, weight, metadata, created_at FROM edges"):
                edge_rows.append((e["source_id"], e["target_id"], e["edge_type"], float(e["weight"] or 0.5),
                                  e["metadata"] or "{}", e["created_at"] or ""))
        conn.close()

    if not dry_run:
        store.db.commit()
        for src, tgt, etype, weight, meta, created in edge_rows:
            s = id_map.get(src)
            t = id_map.get(tgt)
            if not s or not t or s == "dry" or t == "dry" or s == t:
                continue
            rel = RELATION_MAP.get(etype, "semantic")
            # 确定性 edge id：同一个 (源, 目标, 关系) 重复导入不会产生重复边（幂等）
            eid = "edge_" + hashlib.sha1(f"{s}|{t}|{rel}".encode("utf-8")).hexdigest()[:12]
            try:
                store.db.execute(
                    "INSERT OR IGNORE INTO edge(id, source_id, target_id, relation, weight, evidence, meta, valid_from, created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (eid, s, t, rel, min(1.0, max(0.05, weight)), f"mnemon:{etype}", meta,
                     created or store.db.get_meta("import_at") or "", created or ""),
                )
                totals["edges"] += 1
            except Exception as exc:
                log.warning("edge import failed: %s", exc)
        store.db.commit()

    if include_docs and not dry_run:
        totals["docs"] = import_documents(store, root)

    store.db.oplog("import-mnemon", str(root), totals, actor="importer")
    store.db.commit()
    return totals


def import_documents(store, root: Path) -> int:
    """把 Mnemon 的 documents/active/*.md 作为 kind=doc 记忆导入（保留标题与哈希）。"""
    index_file = root / "documents" / "index.json"
    n = 0
    if not index_file.exists():
        return 0
    try:
        idx = json.loads(index_file.read_text(encoding="utf-8"))
    except Exception:
        return 0
    for doc in idx.get("documents", []):
        if doc.get("status") != "active":
            continue
        rel = doc.get("relativePath") or ""
        f = root / rel
        if not f.is_file():
            continue
        try:
            content = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        res = store.remember(
            content,
            kind="doc",
            scope="documents",
            title=doc.get("title", f.stem)[:120],
            tags=[t for t in (doc.get("description") or "").replace("，", ",").split(",") if t][:6],
            source="mnemon-doc",
            importance=0.6,
            meta={"mnemon_doc_id": doc.get("id"), "filename": doc.get("filename"), "description": doc.get("description", "")},
            trigger_grow=False,
        )
        if res.get("created"):
            n += 1
            if doc.get("createdAt"):
                store.db.execute(
                    "UPDATE memory SET created_at=?, updated_at=?, stored_at=? WHERE id=?",
                    (doc["createdAt"].replace(".000Z", "Z")[:19] + "Z", doc["createdAt"].replace(".000Z", "Z")[:19] + "Z",
                     doc["createdAt"].replace(".000Z", "Z")[:19] + "Z", res["id"]),
                )
    store.db.commit()
    return n
