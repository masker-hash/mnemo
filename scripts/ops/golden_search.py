"""搜索基准用例（golden）：给"改检索/排序/出口整形"造一个同输入同输出的对拍手段。

背景：`_search_finalize` 556 行（父条折叠 / 画像置顶 / 出口总闸 / 响应整形混在一起），
评估想继续拆它。搜索侧原本只能靠题库三把尺子看总分，掉一两题分不清是"排序变了"还是
"召回变了"。这个脚本换一种问法：**同一份库、同一批查询，响应逐字节比对**。

为什么用固定新库而不是线上库副本：
- 线上库每天在变（新写入、衰减、gc），今天的基线明天就不成立；
- 固定库能把 12 类情形一次铺齐（近似重复、定义型标题、数值冲突、owner 私有、封档、
  运维单、归档条、外部素材），这些正是排序阶梯会分叉的地方。

用法：
  python scripts/ops/golden_search.py --out golden_search.json     # 生成
  python scripts/ops/golden_search.py --check golden_search.json   # 比对（不一致 → 退出码 1）

环境：需要 MNEMO_MODEL_DIR 指向本地模型目录（向量要真算，hybrid 才走得到）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# 铺库：12 条覆盖不同 kind / scope / 状态，故意留近似重复与数值冲突
SEED = [
    dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口 7788。",
         kind="fact", title="NAS 地址", tags=["infra"]),
    dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口是 7788。",
         kind="fact", title="NAS 地址（重复说法）", tags=["infra"]),
    dict(content="记忆库是什么：自己搭的长期记忆服务，跑在 NAS 上，向量 + 字面双通道。",
         kind="fact", title="记忆库是什么", tags=["mnemo"]),
    dict(content="记忆库容器端口是 7799。",
         kind="fact", title="端口（冲突说法）", tags=["mnemo"]),
    dict(content="主人的常用编辑器是 VS Code，主题用深色。",
         kind="identity", scope="owner", importance=0.9, title="编辑器"),
    dict(content="这段是封档测试：只允许主人看的一段话。",
         kind="note", scope="owner", tags=["vis:sealed"], title="封档条"),
    dict(content=("记忆库的架构说明。" + "写入走单写者、读走只读连接，索引可重建。" * 40)[:900],
         kind="doc", title="记忆库架构"),
    dict(content="报警：NAS 磁盘使用率 87%，超过阈值。",
         kind="alert", title="磁盘报警"),
    dict(content="昨天下午把 NAS 风扇换好了，温度从 58 度降到 44 度。",
         kind="event", title="风扇维修"),
    dict(content="主人喜欢简洁的回答，不要客套话。",
         kind="preference", scope="owner", title="回答偏好"),
    dict(content="外部素材：一份关于向量检索的笔记，来源是公开博客。",
         kind="note", scope="ext:file", title="外部笔记"),
    # 会被归档：用来量「出口总闸」与 include_archived 的差别
    dict(content="这条马上会被归档：临时记录，用完就撤。",
         kind="note", title="待归档条"),
]

# 查询：12 条，覆盖普通 / 定义型 / 私有 / 冲突 / 运维 / 时间 / 外部素材 / 空命中 / 限定 scope / 大 k
QUERIES = [
    dict(name="port", query="记忆库的端口是多少", k=5),
    dict(name="what-is", query="记忆库是什么", k=5),
    dict(name="owner-editor", query="主人的编辑器", k=5),
    dict(name="nas-addr", query="NAS 的内网地址", k=5),
    dict(name="alert", query="磁盘报警", k=5),
    dict(name="yesterday", query="昨天修了什么", k=5),
    dict(name="ext", query="外部资料", k=5),
    dict(name="arch", query="记忆库 架构", k=5),
    dict(name="pref", query="主人的偏好", k=5),
    dict(name="miss", query="zzz 完全不存在的词", k=3),
    dict(name="scope-owner", query="编辑器", k=5, scope="owner"),
    dict(name="bigk", query="记忆库", k=10),
    # 归档条：默认不出，带 include_archived 才出
    dict(name="archived-off", query="临时记录 用完就撤", k=5),
    dict(name="archived-on", query="临时记录 用完就撤", k=5, include_archived=True),
    dict(name="with-profile", query="编辑器用什么", k=3, with_profile=True),
]

# 响应里不该参与比对的字段：耗时必然抖
DROP_KEYS = {"took_ms", "latency_ms", "write_ms"}
DROP_TRACE = {"t_ms", "ms", "since", "now"}
# 时间字段保留结构、抹掉值：两次跑相差几秒，"同输入同输出"不该被它卡住
TIME_KEYS = {"created_at", "updated_at", "last_access_at", "valid_from", "valid_to", "ts"}


def _norm_obj(obj, ids):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in DROP_KEYS:
                continue
            if k in TIME_KEYS and isinstance(v, str) and v:
                out[k] = "<ts>"
                continue
            # channels.recent 的"名次"不稳定：SEED 是同一秒批量写入，recent 通道按时间排序时
            # 多条同值，位次依赖同值行在索引里的实际顺序，两次跑会差 1~2 名（实测 3→4）。
            # 这里只记"有没有被 recent 通道召回"，位次留给题库尺子去量（那边是真实历史数据）。
            if k == "channels" and isinstance(v, dict):
                out[k] = {}
                for kk, vv in sorted(v.items()):
                    if kk == "recent" and isinstance(vv, int):
                        out[k][kk] = int(bool(vv))
                    else:
                        out[k][kk] = _norm_obj(vv, ids)
                continue
            if k == "trace" and isinstance(v, dict):
                out[k] = {}
                for kk, vv in sorted(v.items()):
                    if kk in DROP_TRACE:
                        continue
                    # trace.recent 是"在 recent 通道里的名次"，与上面的 channels.recent 同因不稳，
                    # 只记是否有名次（>0），不记第几名。
                    if kk == "recent" and isinstance(vv, int):
                        out[k][kk] = int(bool(vv))
                        continue
                    out[k][kk] = _norm_obj(vv, ids)
                continue
            if k in ("id", "mid", "merged_with", "source_id") and isinstance(v, str):
                out[k] = ids.get(v, v)
                continue
            out[k] = _norm_obj(v, ids)
        return out
    if isinstance(obj, list):
        return [_norm_obj(x, ids) for x in obj]
    if isinstance(obj, str):
        # 正文里可能嵌 mem_xxx（审计/边），一并归一
        for k, v in ids.items():
            if k in obj:
                obj = obj.replace(k, v)
        return obj
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def run():
    tmp = tempfile.mkdtemp(prefix="mnemo-golden-search-")
    os.environ["MNEMO_DATA_DIR"] = tmp
    os.environ.setdefault("MNEMO_TOKEN", "t")
    os.environ.setdefault("MNEMO_PREWARM_DELAY", "9999")

    from mnemo.config import Settings
    from mnemo.store import MemoryStore

    st = MemoryStore(Settings.from_env())
    written = []
    for kw in SEED:
        r = st.remember(**kw, trigger_grow=False)
        written.append(r.get("id") or "")
    # 最后一条归档（用 update 的 state 口，走真实路径）
    if written[-1]:
        st.update(written[-1], state="archived")

    # id → m1..mn 按写入顺序（与 rowid 一致，且与随机 id 无关）
    ids = {}
    for i, raw in enumerate(written, 1):
        if raw:
            ids[raw] = "m%d" % i
    # 兜底：任何没进 written 的（理论上没有）也一并归一
    for i, r in enumerate(st.db.q("SELECT id FROM memory ORDER BY rowid"), 1):
        ids.setdefault(r["id"], "m%d" % i)

    out = {"cases": []}
    for qd in QUERIES:
        kw = {k: v for k, v in qd.items() if k not in ("name", "query")}
        try:
            resp = st.search(qd["query"], **kw)
            body = _norm_obj(resp, ids)
            out["cases"].append({"case": qd["name"], "k": kw.get("k"), "ok": body})
        except Exception as exc:
            out["cases"].append({"case": qd["name"], "error": type(exc).__name__ + ": " + str(exc)[:120]})
    st.close()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--check")
    a = ap.parse_args()
    data = run()
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print("写出 %s（%d 查询，res 条数 %d）" % (
            a.out, len(data["cases"]),
            sum(len((c.get("ok") or {}).get("results") or []) for c in data["cases"])))
        return 0
    if a.check:
        want = Path(a.check).read_text(encoding="utf-8")
        if want == text:
            print("OK 与基准逐字节一致")
            return 0
        import difflib
        diff = list(difflib.unified_diff(want.splitlines(), text.splitlines(), "基准", "本次", lineterm="", n=2))
        print("不一致，差异 %d 行：" % len(diff))
        for ln in diff[:40]:
            print(ln)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
