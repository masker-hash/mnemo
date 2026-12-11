# -*- coding: utf-8 -*-
"""Mem0（国外开源，2.2.1）在 78 道真题上跑一遍。
口径：原样存入（infer=False，不调大模型抽取），检索走向量；向量用本机 qwen3-emb-0.6b，
存储用 qdrant 本地文件。这样不花 API 钱，也避开「它的抽取质量」这个和检索无关的变量。
"""
import json, os, shutil, sys, time

ROOT = r"F:\AI-WORK\记忆库"
BENCH = os.path.join(ROOT, "题库-外挂", "bench")
QDIR = r"F:\Temp\r78\qdrant_mem0"
SMALL = len(sys.argv) > 1 and sys.argv[1] == "smoke"

def jsonl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]

corpus = jsonl(os.path.join(BENCH, "v2", "corpus.jsonl"))
qs = jsonl(os.path.join(BENCH, "v2", "questions.jsonl"))
ng = jsonl(os.path.join(BENCH, "v2", "questions_absent.jsonl"))
if SMALL:
    corpus, qs, ng = corpus[:10], qs[:3], ng[:1]

from mem0 import Memory
cfg = {
    "embedder": {"provider": "huggingface",
                 "config": {"model": os.path.join(ROOT, "models", "qwen3-emb-0.6b"),
                            "embedding_dims": 1024,
                            "model_kwargs": {"device": "cpu"}}},
    "llm": {"provider": "openai", "config": {"api_key": "dummy-not-used", "openai_base_url": "http://127.0.0.1:1"}},
    "vector_store": {"provider": "qdrant",
                     "config": {"path": QDIR, "collection_name": "bench78",
                                "embedding_model_dims": 1024,
                                "on_disk": True}},
}
if os.path.isdir(QDIR):
    shutil.rmtree(QDIR)
print("初始化 Mem0 …", flush=True)
mem = Memory.from_config(cfg)

t0 = time.time()
added = 0
for c in corpus:
    mem.add(c["content"], user_id="bench", infer=False,
            metadata={"cid": c["id"], "title": c.get("title", "")})
    added += 1
    if added % 20 == 0:
        print("  写入 %d/%d  %.0fs" % (added, len(corpus), time.time() - t0), flush=True)
print("写入完成 %d 条，%.0fs" % (added, time.time() - t0), flush=True)

rows = []
for q in qs + ng:
    got = mem.search(q["q"], filters={"user_id": "bench"}, limit=5)
    items = got.get("results") if isinstance(got, dict) else got
    ids = []
    for it in (items or []):
        cid = ((it.get("metadata") or {}).get("cid")) if isinstance(it, dict) else None
        if cid:
            ids.append(cid)
    pos = 99
    for g in (q.get("gold") or []):
        if g in ids:
            pos = min(pos, ids.index(g) + 1)
    rows.append({"id": q["id"], "band": q.get("band", "absent"), "rank": pos, "top": ids})

real = [r for r in rows if r["band"] != "absent"]
hit1 = sum(1 for r in real if r["rank"] == 1)
hit3 = sum(1 for r in real if r["rank"] <= 3)
n = len(real)
print("\nMem0（原样存 + qwen 向量）：@1 %d/%d = %.1f%%　@3 %d/%d = %.1f%%"
      % (hit1, n, 100.0 * hit1 / n, hit3, n, 100.0 * hit3 / n))
bands = {}
for r in real:
    b = bands.setdefault(r["band"], [0, 0])
    b[1] += 1
    if r["rank"] == 1:
        b[0] += 1
print("  分档：" + "　".join("%s %d/%d" % (k, v[0], v[1]) for k, v in bands.items()))

if not SMALL:
    with open(r"F:\Temp\r78\mem0_78.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    print("逐题名次 -> F:\\Temp\\r78\\mem0_78.json")

