"""注入基准用例（golden）：给"改 inject.build"造一个同输入同输出的对拍手段。

背景：`inject.build` 641 行，是最后一个没拆的长函数；它的问题不是"长"，是**顺序 + 预算**耦合——
每一段都可能因为字数不够/分数断层而少给一条，靠题库尺子（89/90）分不清"排序变了"还是"预算少给了"。
这个脚本换一种量法：固定库 + 固定 12 组注入参数，输出响应逐字节比对。

与 golden_search 的差别：
- 入口是 `inject.build(store, query, ...)`，不是 store.search；
- 返回里有 `chars` / `count` / `skipped_*` / `reason` 这些**预算与门**的证据，必须一起比；
- 每条 item 的 text 是拼好的一段（标题+正文+来源），比 raw 结果更能反映"怎么给"。

用法：
  python scripts/ops/golden_inject.py --out golden_inject.json
  python scripts/ops/golden_inject.py --check golden_inject.json

环境：需要 MNEMO_MODEL_DIR（向量要真算）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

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
    dict(content="部署记忆库的流程：先跑发布.ps1，再跑上线.ps1，最后看巡检日志。",
         kind="procedure", title="部署流程"),
    dict(content="记忆库的访问口令是 占位口令不写真值，只放在本机 secrets 里。",
         kind="fact", title="访问口令"),
    dict(content="昨天下午把 NAS 风扇换好了，温度从 58 度降到 44 度。",
         kind="event", title="风扇维修"),
    dict(content="外部素材：一份关于向量检索的笔记，来源是公开博客。",
         kind="note", scope="ext:file", title="外部笔记"),
    # 以下三条专为 inject 的三个分支铺的：
    # ① 外挂笔记配额（ext:edgeever 默认只给 1 席；这里铺 3 条，保证配额一定被打满）
    dict(content="Joplin 怎么同步：用 Syncthing 同步笔记目录，手机端只读。",
         kind="note", scope="ext:edgeever", title="Joplin 同步"),
    dict(content="Joplin 同步方案二：用 WebDAV 挂载，冲突少见。",
         kind="note", scope="ext:edgeever", title="Joplin 同步（方案二）"),
    dict(content="Joplin 同步常见问题：目录权限不对会静默失败。",
         kind="note", scope="ext:edgeever", title="Joplin 同步（坑）"),
    # ② 反思聚合条（问属性时会被剔掉）；刻意写成"体重目标"好让属性问句召回到它
    dict(content="反思聚合：主人的体重目标这周从 90 公斤降到 76 公斤。",
         kind="insight", source="reflection", title="反思聚合"),
    # ③ 属性问句的目标（体重/身高这类直接给值的短条）
    dict(content="主人的体重是 76 公斤，身高 178。",
         kind="identity", scope="owner", title="身体数据"),
]

# 12 组：覆盖 wide/strict、非信息、笔记意图、规则、凭据、多主体、时间意图、分域、群聊私事、紧预算、印象
CASES = [
    dict(name="port-wide", query="记忆库的端口是多少", k=6, max_n=6, max_chars=900),
    dict(name="what-strict", query="记忆库是什么", k=3, max_n=3, max_chars=600, mode="strict"),
    dict(name="noninfo", query="继续", k=6, max_n=6),
    dict(name="note-intent", query="记一下：明天买一块硬盘", k=6, max_n=6),
    dict(name="rule-flow", query="部署记忆库先跑什么流程", k=6, max_n=6),
    dict(name="cred", query="记忆库的访问口令是多少", k=6, max_n=6),
    dict(name="multi-subject", query="NAS 的地址和端口分别是什么", k=6, max_n=6),
    dict(name="past-intent", query="上次记忆库端口是多少来着", k=6, max_n=6),
    dict(name="scope-owner", query="编辑器用什么", k=5, max_n=5, scope="owner"),
    dict(name="group-chat", query="今天聊了什么", k=5, max_n=5, channel="group", group="g123"),
    dict(name="group-private", query="我的微信号是多少", k=5, max_n=5, channel="group", group="g123"),
    # wide 会把 max_chars 抬到至少 1500（见 build 里 1141/1148），紧预算只有 strict 量得出来
    dict(name="tight-budget", query="记忆库", k=6, max_n=6, max_chars=220, mode="strict"),
    # 三个分支专项：属性问句（剔反思聚合）、外挂笔记配额、反思条本身
    dict(name="attr-ask", query="主人的体重大概多少", k=6, max_n=6),
    dict(name="agg-ask", query="体重目标是多少", k=6, max_n=6),
    dict(name="note-heavy", query="Joplin 怎么同步", k=6, max_n=6),
    dict(name="reflection-ask", query="这几天工作集中在哪", k=6, max_n=6),
]

DROP_KEYS = {"took_ms", "latency_ms"}
TIME_KEYS = {"created_at", "updated_at", "last_access_at", "valid_from", "valid_to", "ts"}


def _norm(obj, ids):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in DROP_KEYS or k == "trace_id":
                continue
            if k in TIME_KEYS and isinstance(v, str) and v:
                out[k] = "<ts>"
                continue
            out[k] = _norm(v, ids)
        return out
    if isinstance(obj, list):
        return [_norm(x, ids) for x in obj]
    if isinstance(obj, str):
        for k, v in ids.items():
            if k in obj:
                obj = obj.replace(k, v)
        return obj
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def run():
    tmp = tempfile.mkdtemp(prefix="mnemo-golden-inject-")
    os.environ["MNEMO_DATA_DIR"] = tmp
    os.environ.setdefault("MNEMO_TOKEN", "t")
    os.environ.setdefault("MNEMO_PREWARM_DELAY", "9999")

    from mnemo.config import Settings
    from mnemo.inject import build as inject_build
    from mnemo.store import MemoryStore

    st = MemoryStore(Settings.from_env())
    written = []
    for kw in SEED:
        written.append(st.remember(**kw, trigger_grow=False).get("id") or "")
    ids = {}
    for i, raw in enumerate(written, 1):
        if raw:
            ids[raw] = "m%d" % i
    for i, r in enumerate(st.db.q("SELECT id FROM memory ORDER BY rowid"), 1):
        ids.setdefault(r["id"], "m%d" % i)

    out = {"cases": []}
    for c in CASES:
        kw = {k: v for k, v in c.items() if k not in ("name", "query")}
        try:
            resp = inject_build(st, c["query"], **kw)
            out["cases"].append({"case": c["name"], "ok": _norm(resp, ids)})
        except Exception as exc:
            out["cases"].append({"case": c["name"], "error": type(exc).__name__ + ": " + str(exc)[:160]})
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
        print("写出 %s（%d 组；注入条数合计 %d）" % (
            a.out, len(data["cases"]),
            sum(int((c.get("ok") or {}).get("count") or 0) for c in data["cases"])))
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
