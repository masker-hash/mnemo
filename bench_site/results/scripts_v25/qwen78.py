# -*- coding: utf-8 -*-
"""及格线 QWEN-RAG：用本地 Qwen3-Embedding-0.6B 做纯向量检索，跑 78 道真题 + 14 假题。
语料 = v2 corpus（标题 + 正文），与 mnemo 入库口径一致；查询走 Qwen3 官方 instruct 前缀。
"""
import json, os, time
import numpy as np

ROOT = r"F:\AI-WORK\记忆库"
BENCH = os.path.join(ROOT, "题库-外挂", "bench")
MODEL = os.path.join(ROOT, "models", "qwen3-emb-0.6b")

def jsonl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]

corpus = jsonl(os.path.join(BENCH, "v2", "corpus.jsonl"))
qs = jsonl(os.path.join(BENCH, "v2", "questions.jsonl"))
ng = jsonl(os.path.join(BENCH, "v2", "questions_absent.jsonl"))

docs = [(c["id"], (c.get("title", "") + "。" + c["content"]).strip()) for c in corpus]
queries = [(q["id"], q["q"], q.get("gold") or [], q.get("band", "absent")) for q in qs + ng]

from sentence_transformers import SentenceTransformer
print("加载模型 …", flush=True)
m = SentenceTransformer(MODEL, device="cpu", trust_remote_code=True)
m.max_seq_length = 512

t0 = time.time()
dv = m.encode([t for _, t in docs], batch_size=8, normalize_embeddings=True,
              show_progress_bar=False, convert_to_numpy=True)
print("语料 %d 条编码完 %.0fs" % (len(docs), time.time() - t0), flush=True)

qtexts = ["Instruct: 给定一条生活记忆的提问，找出最相关的那条记忆\nQuery: " + q for _, q, _, _ in queries]
qv = m.encode(qtexts, batch_size=4, normalize_embeddings=True,
              show_progress_bar=False, convert_to_numpy=True)
print("题目 %d 道编码完 累计 %.0fs" % (len(queries), time.time() - t0), flush=True)

sim = qv @ dv.T
order_all = np.argsort(-sim, axis=1)[:, :5]

rows = []
for i, (qid, q, golds, band) in enumerate(queries):
    top = [docs[j][0] for j in order_all[i]]
    pos = 99
    for g in golds:
        if g in top:
            pos = min(pos, top.index(g) + 1)
    rows.append({"id": qid, "band": band, "rank": pos, "top": top})

real = [r for r in rows if r["band"] != "absent"]
hit1 = sum(1 for r in real if r["rank"] == 1)
hit3 = sum(1 for r in real if r["rank"] <= 3)
n = len(real)
print("\nQWEN-RAG（Qwen3-Emb-0.6B 纯向量）：@1 %d/%d = %.1f%%　@3 %d/%d = %.1f%%"
      % (hit1, n, 100.0 * hit1 / n, hit3, n, 100.0 * hit3 / n))
bands = {}
for r in real:
    b = bands.setdefault(r["band"], [0, 0])
    b[1] += 1
    if r["rank"] == 1:
        b[0] += 1
print("  分档：" + "　".join("%s %d/%d" % (k, v[0], v[1]) for k, v in bands.items()))
print("假题 14 道：纯向量没有拒答能力，返回前五 → 硬答 14/14")
print("单题耗时约 %.0f ms（118 条库）" % (1000.0 * (time.time() - t0) / (len(docs) + len(queries))))

with open(r"F:\Temp\qwen_78.json", "w", encoding="utf-8") as f:
    json.dump(rows, f, ensure_ascii=False, indent=1)
print("逐题名次 -> F:\\Temp\\qwen_78.json")
